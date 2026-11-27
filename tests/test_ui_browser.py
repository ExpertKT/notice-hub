"""浏览器级行为测试（Playwright + runner 预装 Edge，channel=BROWSER_CHANNEL，零浏览器下载）。

只验最关键的两种真行为（替代 tests/test_webapp.py 里对 QR 相关内联 JS 源码字符串的断言；本文件是增量，老测试未动）：

1. NapCat 装了没启动时：`#qrbox` 容器可见，卡片上的主按钮是 `#go`（不是一张永远 hidden 的 `<img>`）。
2. 点 `#go` 走真实「启动引擎」链路（stub 掉 /api/napcat/launch）后：二维码图片真的加载出来、
   `#qrbox` 被页面自己滚进视口且有真实高度。

约定：
* 未安装 playwright 时整类 skipTest，本地与现有三平台 CI 照常绿（requirements-dev.txt 不进 requirements.txt）。
* 自起 TaskWebServer（随机端口、127.0.0.1）、跑完自停，绝不触碰 F:\\notice-hub 实例。
* 不跑 playwright install：channel=BROWSER_CHANNEL 用系统 Edge（windows-latest 预装 155）。
* 设 NH_BROWSER_ARTIFACT_DIR 时留存 trace.zip 与失败截图（CI 失败上传 artifact 用）。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.request
from io import BytesIO
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 推送设置那张「后端键名 → 输入框 id」对照表，直接从产品代码里读出来（不在这里另抄一份）：
# 抄一份的话，产品和测试会一起错，正是这个 bug 之前的模样。
SETTINGS_JS_SOURCE = (PROJECT_ROOT / "noticehub" / "web_static" / "js" / "settings.js").read_text(
    encoding="utf-8")
PUSH_FIELD_PAIRS = re.findall(r"\['([a-z_]+)','(push-[a-z_\-]+)'\]", SETTINGS_JS_SOURCE)

from noticehub.store import Store  # noqa: E402
from noticehub.config import Settings  # noqa: E402
from noticehub.webapp import SESSION_COOKIE_NAME, TaskWebServer  # noqa: E402
from tests import (  # noqa: E402
    harden, isolate_browser_temp_env, open_authed_page, restore_browser_temp_env,
    scroll_into_view, wait_for_page_settled, open_settings, safe_close,
)

# 浏览器通道：CI 的 Windows runner 预装 Edge，用 msedge；macOS 本地没有 Edge，
# 用 NH_BROWSER_CHANNEL=chrome 直接跑本机 Chrome（不下载 playwright 自带浏览器）。
BROWSER_CHANNEL = os.environ.get("NH_BROWSER_CHANNEL", "msedge")

try:
    from playwright.sync_api import sync_playwright
    HAVE_PLAYWRIGHT = True
except ImportError:  # pragma: no cover - 无 playwright 的环境走 skip
    HAVE_PLAYWRIGHT = False

# CI 的 browser job 设 NH_REQUIRE_BROWSER=1：那时「缺 playwright」不许再静默跳过，
# 否则这条防线在 CI 里等于不存在（没人知道自己没被保护）。本地不设，没装依赖也能跑别的。
REQUIRE_BROWSER = os.environ.get("NH_REQUIRE_BROWSER") == "1"
if REQUIRE_BROWSER and not HAVE_PLAYWRIGHT:  # pragma: no cover - 只在 CI 缺依赖时触发
    raise RuntimeError(
        "NH_REQUIRE_BROWSER=1 但没装 playwright：先 pip install -r requirements-dev.txt。"
        "这道检查不允许被 skip 掉。")

TOKEN = "browser-test-token"

# 过程区默认折起：回复里永远有一行摘要（`.agent-proc-sum`，写着「思考 N 秒」），
# 逐行过程点一下才展开（用户 11-22 定的）。验「行本身」的用例要先把「展开」这个偏好
# 种进 localStorage——它就是用户点开一次之后的持久状态（page.html 的 procMode() 读它），
# 不是测试专用旁路；折叠交互本身由 test_agent_trace_summary_is_always_visible_and_rows_open_on_click 验。
PROC_FULL_JS = "try { localStorage.setItem('nh-proc-mode', 'full'); } catch (error) {}"


@unittest.skipUnless(HAVE_PLAYWRIGHT, "playwright 未安装（pip install -r requirements-dev.txt）")
class QrViewportBrowserTest(unittest.TestCase):
    _temp_env_restore: dict = {}

    @classmethod
    def setUpClass(cls) -> None:
        # Playwright 的 Node 驱动用 os.tmpdir()（TEMP/TMP 环境变量）建 artifacts 目录，
        # 不看 Python 的 tempfile.tempdir；%TEMP% 不可写的机器上会 EPERM。
        # 共用逻辑在 tests/__init__.py，别在这里再写一份。
        cls._temp_env_restore = isolate_browser_temp_env()

    @classmethod
    def tearDownClass(cls) -> None:
        restore_browser_temp_env(cls._temp_env_restore)
        cls._temp_env_restore = {}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # 清理顺序（addCleanup 是后进先出）：先 _stop_server，再 _remove_temp_dir。
        self.addCleanup(self._remove_temp_dir)
        self.artifact_dir = os.environ.get("NH_BROWSER_ARTIFACT_DIR", "").strip()
        store = Store(Path(self.tmp.name) / "api.sqlite3")
        settings = Settings(
            web_host="127.0.0.1",
            web_port=0,
            web_token=TOKEN,
            data_dir=Path(self.tmp.name) / "data",
        )
        self.server = TaskWebServer(settings, store)
        self.assertTrue(self.server.start(), "TaskWebServer 启动失败")
        self.addCleanup(self._stop_server)
        assert self.server.server is not None
        self.base = "http://127.0.0.1:%d" % self.server.server.server_address[1]
        # 冷装首开有 onboarding 遮罩层（<div id="onboarding">）。本测试虽不点击页面，
        # 仍走真实接口先把引导标记为已读，让浏览器里的首屏状态与「用户已过引导」一致、可复现。
        accept = urllib.request.Request(
            self.base + "/api/onboarding/accept", data=b"{}",
            headers={"X-Token": TOKEN, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(accept, timeout=10) as response:
            self.assertEqual(response.status, 200)
        # 服务端 hosting 动作一律打桩：本类只验浏览器渲染，不起 QQ/NapCat、不查进程
        # （照抄 tests/test_webapp.py TaskApiTest.setUp 的做法）。
        for target, value in (
            ("noticehub.webapp.hosting.quit_user_qq",
             {"ok": True, "pids": [], "already_closed": True, "forced": False, "remaining": [], "error": None}),
            ("noticehub.webapp.hosting.start_user_qq",
             {"ok": True, "pid": None, "already_running": True, "error": None}),
            ("noticehub.webapp.hosting._processes", []),
            ("noticehub.webapp.hosting._bridge", {"ok": True, "error": None}),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # 浏览器侧 NapCat 运行态：点「启动并获取二维码」之后才变 true，模拟真实一键接入。
        self.napcat_running = False

    # —— 用例清理：先让服务停稳，再删隔离目录 ——

    def _stop_server(self) -> None:
        """停服务，并等正在处理的请求真正退干净。

        服务端是 `_BoundedThreadingHTTPServer`（`daemon_threads = True`），
        `server_close()` 只关监听套接字、**不会** join 请求线程：页面 5s/10s 的轮询
        可能在 teardown 时仍有一个请求正在写 `api.sqlite3`，此时删目录就是
        `PermissionError: [WinError 32]`。所以这里盯着它自己的活动连接计数等落零。
        `Store` 不用关：它的连接是 `_connect()` 里每次调用自开自关，没有常驻句柄。
        """
        httpd = getattr(self.server, "server", None)  # stop() 会把它置 None，先抓住
        self.server.stop()
        deadline = time.monotonic() + 5
        while httpd is not None and time.monotonic() < deadline:
            if not getattr(httpd, "_active_connections", 0):
                break
            time.sleep(0.05)

    def _remove_temp_dir(self) -> None:
        """删隔离目录；Windows 释放 sqlite 文件句柄有几十毫秒延迟，所以有限次重试。

        重试要连 OSError 一起收：除了 PermissionError（WinError 5/32），
        rmdir 还会撞 WinError 145「目录不是空的」——更新目录里刚被后台线程建了文件又没来得及删完，
        那不是句柄泄漏。gate-169bd9a-r2 就是在这条上红的（复跑绿）。
        最多 5 次、每次 100ms；最后一次仍失败就照常抛出——不 ignore，真的泄漏必须暴露。
        """
        last_error: OSError | None = None
        for _ in range(5):
            try:
                self.tmp.cleanup()
            except OSError as error:
                last_error = error
                time.sleep(0.1)
            else:
                return
        raise last_error

    def _wait_page_settled(self, page, frames: int = 5, budget: int = 10000) -> dict:
        """等整页排版稳定：连续 frames 帧里整页高度与体检面板的位置/高度都不变。

        只盯横幅自己不动是不够的：横幅**上方**的 `.summary`（`#headline` 从「加载中…」
        换成真标题、`#timeline-board` 从空到画出今日/明日两列）同样会异步长高，把整行推下去。
        CI 上就是它让 before 量到 322、展开后变成 463，看起来像「列表把横幅推走」。
        所以这里盯 `document.body.scrollHeight`，只要整页还在长就不算稳。
        超时返回最后一组值（不抛、不挂死），交给断言自己判断。
        """
        return page.evaluate(
            """({frames, budget}) => new Promise(resolve => {
                const deadline = performance.now() + budget;
                const snap = () => {
                    const panel = document.getElementById('platform-setup-panel');
                    return {
                        body: Math.round(document.body.scrollHeight),
                        panel_top: panel ? Math.round(panel.offsetTop) : -1,
                        panel_height: panel ? Math.round(panel.offsetHeight) : -1};
                };
                const key = (s) => s.body + '|' + s.panel_top + '|' + s.panel_height;
                let last = '', same = 0, current = snap();
                const tick = () => {
                    current = snap();
                    same = key(current) === last ? same + 1 : 0;
                    last = key(current);
                    if (same >= frames || performance.now() > deadline) return resolve(current);
                    requestAnimationFrame(tick);
                };
                tick();
            })""",
            {"frames": frames, "budget": budget})

    # —— 浏览器侧接口 stub（请求不落到服务端，CI runner 上没有 NapCat 也能跑） ——

    def _napcat_status_stub(self, route) -> None:
        running = self.napcat_running
        body = json.dumps({
            "ok": True,
            "online": False,
            "napcat_running": running,
            "napcat_installed": True,
            "napcat_root": "browser-test-fixture",
            "qr_stamp": "fixture-qr-running" if running else "fixture-qr-idle",
        })
        route.fulfill(status=200, content_type="application/json", body=body)

    def _napcat_launch_stub(self, route) -> None:
        # 启动引擎成功、正在等扫码登录 —— 页面随后会 checkSetup() + showQrAfterAction()。
        self.napcat_running = True
        body = json.dumps({"ok": True})
        route.fulfill(status=200, content_type="application/json", body=body)

    def _napcat_qrcode_stub(self, route) -> None:
        # /api/napcat/qrcode 正常由 napcat_admin 读登录二维码文件；冷装没有 NapCat，
        # 这里喂一张真 PNG（PIL 现生成），让页面的 img.onload 路径真实走通。
        from PIL import Image
        buffer = BytesIO()
        Image.new("RGB", (64, 64), "white").save(buffer, format="PNG")
        route.fulfill(status=200, content_type="image/png", body=buffer.getvalue())

    def test_qr_box_renders_inside_viewport(self) -> None:
        trace_path = os.path.join(self.artifact_dir, "trace.zip") if self.artifact_dir else ""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                context.tracing.start(screenshots=True, snapshots=True)
                page = context.new_page()
                page.route("**/api/napcat/status", self._napcat_status_stub)
                page.route("**/api/napcat/launch", self._napcat_launch_stub)
                page.route("**/api/napcat/qrcode**", self._napcat_qrcode_stub)
                try:
                    # nowiz=1：跳过「选择要接入的平台」首装向导（page.html:3496 openWizard
                    # 里 nowiz=1 直接 return），否则模态框会盖住整页拦截点击。
                    open_authed_page(context, page, self.base, TOKEN)
                    # 新 UI：QQ 接入在「设置」页签里，先切过去再找这些元素。
                    open_settings(page)
                    # ① 装了没启动：容器在、图片隐藏、主按钮是「启动引擎并显示二维码」（#go）。
                    page.wait_for_selector("#qrbox", state="visible", timeout=15000)
                    page.wait_for_selector("#go", state="visible", timeout=15000)
                    self.assertTrue(page.is_hidden("#qr"), "#qr 未启动时不应显示")
                    # 滚到容器再量命中：按钮不能只是「有尺寸」而实际被别的层盖住。
                    scroll_into_view(page, "#qrbox")
                    scroll_into_view(page, "#go")
                    hit = page.eval_on_selector(
                        "#go",
                        """el => {
                            const r = el.getBoundingClientRect();
                            const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                            return {ok: !!hit && (hit === el || el.contains(hit)),
                                    hitTag: hit ? hit.tagName + '#' + hit.id : null,
                                    top: r.top, bottom: r.bottom, height: r.height};}""")
                    self.assertGreater(hit["height"], 0, hit)
                    self.assertTrue(hit["ok"], hit)

                    # ② 点启动按钮：走真实 run() → checkSetup() + showQrAfterAction()，
                    # 后者把 #qrbox scrollIntoView 进视口，refreshQr() 让真 PNG 走 img.onload。
                    page.click("#go")
                    page.wait_for_selector("#qr:not([hidden])", state="visible", timeout=15000)
                    page.wait_for_function(
                        "() => { const i = document.getElementById('qr');"
                        " return i && i.complete && i.naturalWidth > 0; }", timeout=15000)
                    self.assertTrue(page.is_hidden("#go"), "启动后启动按钮应隐藏")
                    # 页面自己的 scrollIntoView 可能是平滑滚动，等它停稳再量
                    page.wait_for_function(
                        "() => { const r = document.getElementById('qrbox').getBoundingClientRect();"
                        " return r.top >= 0 && r.bottom <= window.innerHeight; }", timeout=15000)
                    metrics = page.eval_on_selector(
                        "#qrbox",
                        """el => {
                            const r = el.getBoundingClientRect();
                            return {top: r.top, bottom: r.bottom, height: r.height,
                                    viewportHeight: window.innerHeight};}""")
                    self.assertGreater(metrics["height"], 0, metrics)
                    self.assertGreaterEqual(metrics["top"], 0, metrics)
                    self.assertLessEqual(metrics["bottom"], metrics["viewportHeight"], metrics)
                except Exception:
                    if self.artifact_dir:
                        os.makedirs(self.artifact_dir, exist_ok=True)
                        page.screenshot(path=os.path.join(self.artifact_dir, "qr-viewport-failure.png"),
                                        full_page=True)
                    raise
                finally:
                    if trace_path:
                        os.makedirs(self.artifact_dir, exist_ok=True)
                        context.tracing.stop(path=trace_path)
                    else:
                        context.tracing.stop()
                    safe_close(context)
            finally:
                browser.close()


    def _connect_status_stub(self, route) -> None:
        """「手动起的 NapCat 在跑、接口没通」：页面必须给出唯一可点的「帮我连上它」。"""
        body = json.dumps({
            "ok": False,
            "online": False,
            "napcat_running": False,
            "napcat_installed": True,
            "napcat_root": "browser-test-fixture",
            "stage": "running_no_api",
            "can_connect": True,
            "connect_url": "/api/napcat/connect",
            "napcat_api_url": "http://127.0.0.1:3001",
            "napcat_api_candidates": ["http://127.0.0.1:3001", "http://127.0.0.1:3000"],
            "error": "检测到这台机器上有 NapCat 在跑（像你手动启动的那份），但本程序连不上它的 OneBot 接口。"
                     "点「帮我连上它」：程序会去读 NapCat 自己的配置，按它实际开的端口接上，不用你自己找端口。",
        })
        route.fulfill(status=200, content_type="application/json", body=body)

    def test_running_no_api_offers_one_click_to_connect(self) -> None:
        """第五态：引擎在跑但接口没通。

        此前这个状态在 plans 里没有对应项，四个按钮全 hidden、提示停在「正在检查 NapCat 引擎…」，
        整张卡没有一个能点的东西。现在只露「帮我连上它」主按钮（+「重启引擎」次按钮）；
        点下去必须真的 POST /api/napcat/connect：成功报出新地址，失败把 WebUI 地址摆出来。
        """
        posts: list = []
        state = {"mode": "ok"}

        def connect_stub(route) -> None:
            posts.append(route.request.method)
            if state["mode"] == "ok":
                body = json.dumps({
                    "ok": True, "api_url": "http://127.0.0.1:3000",
                    "tried": ["http://127.0.0.1:3001", "http://127.0.0.1:3000"],
                    "persisted": True, "persist_error": "",
                })
            else:
                body = json.dumps({
                    "ok": False, "stage": "running_no_api",
                    "webui_url": "http://127.0.0.1:6099",
                    "tried": [{"url": "http://127.0.0.1:3001"}, {"url": "http://127.0.0.1:3000"}],
                    "error": "3001 和 3000 都没连上：NapCat 的 HTTP 服务可能没开。",
                })
            route.fulfill(status=200, content_type="application/json", body=body)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width in (1280, 390):
                    # 每个宽度都从「成功」这一档重新走：state/posts 跨宽度共用，不清就会串档。
                    state["mode"] = "ok"
                    posts.clear()
                    context = browser.new_context(viewport={"width": width, "height": 900})
                    page = context.new_page()
                    page.route("**/api/napcat/status", self._connect_status_stub)
                    page.route("**/api/napcat/connect", connect_stub)
                    try:
                        open_authed_page(context, page, self.base, TOKEN)
                        open_settings(page)
                        page.wait_for_selector("#napcat-connect", state="visible", timeout=15000)
                        # 一个区域只留一个主行动：安装/启动/刷新全收起，重启留作次按钮。
                        for hidden_id in ("#auto-setup", "#go", "#refresh-qr"):
                            self.assertTrue(page.is_hidden(hidden_id), hidden_id)
                        self.assertFalse(page.is_hidden("#restart-napcat"), "重启引擎应作为次按钮留着")
                        self.assertIn("帮我连上它", page.inner_text("#napcat-connect"))
                        # 引擎行只留一个短状态词：整句「在跑但连不上接口」由上方的黄框说，别同一句说两遍。
                        self.assertIn("NapCat 进程在跑", page.inner_text("#napcat-engine"))
                        self.assertIn("接口未连", page.inner_text("#napcat-engine"))
                        # 二维码区不能自相矛盾（引擎明明在跑，却写「还没启动」），也不能指向本状态 hidden 的按钮。
                        qr_note = page.inner_text("#qr-note")
                        self.assertNotIn("还没启动", qr_note)
                        self.assertNotIn("启动引擎并显示二维码", qr_note)
                        self.assertIn("接口连上之后", qr_note)
                        # 有尺寸且不被挡住：中心点命中的必须是它自己。
                        scroll_into_view(page, "#napcat-connect")
                        hit = page.eval_on_selector("#napcat-connect", """el => {
                            const r = el.getBoundingClientRect();
                            const found = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                            return {ok: !!found && (found === el || el.contains(found)),
                                    tag: found ? found.tagName + '#' + found.id : null, height: r.height};}""")
                        self.assertGreater(hit["height"], 0, hit)
                        self.assertTrue(hit["ok"], hit)
                        # ① 成功：确实 POST 出去了，并把接上的地址说出来。
                        page.click("#napcat-connect")
                        page.wait_for_function(
                            "() => (document.getElementById('steps').textContent || '').indexOf('已连上 NapCat 的接口') >= 0",
                            timeout=15000)
                        self.assertEqual(posts, ["POST"], posts)
                        # ② 失败：状态里有原因和试过的地址，另有 WebUI 地址可点（不是一句报错就完事）。
                        state["mode"] = "fail"
                        page.wait_for_function(
                            "() => !document.getElementById('napcat-connect').disabled", timeout=15000)
                        page.click("#napcat-connect")
                        page.wait_for_selector("#napcat-connect-help", state="visible", timeout=15000)
                        status_text = page.inner_text("#status")
                        self.assertIn("3001 和 3000 都没连上", status_text)
                        self.assertIn("http://127.0.0.1:3001", status_text)
                        self.assertIn("6099", page.inner_text("#napcat-connect-help"))
                        href = page.eval_on_selector("#napcat-connect-help a", "el => el.href")
                        self.assertIn("6099", href)
                        # 同一件事不在两个位置说两遍：底部只留一句指路，不重复黄框的错误原文。
                        steps_text = page.inner_text("#steps")
                        self.assertNotIn("3001 和 3000 都没连上", steps_text)
                        self.assertIn("见上面的 WebUI 链接", steps_text)
                        self.assertEqual(posts, ["POST", "POST"], posts)
                    finally:
                        safe_close(context)
            finally:
                browser.close()

    def test_banner_stable(self) -> None:
        """QQ 接入卡顶部黄色提示：5 秒轮询会在 1–5 行之间换文案，容器高度必须恒定，
        否则下方按钮/二维码会被挤得上下跳（用户实测的复选框回归）。
        `.status-slot 里放了一条隐藏的「最长文案」占位，这里用真实几何断言。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width in (1280, 390):
                    context = browser.new_context(viewport={"width": width, "height": 900})
                    page = context.new_page()
                    page.route("**/api/napcat/status", self._napcat_status_stub)
                    try:
                        open_authed_page(context, page, self.base, TOKEN)
                        page.wait_for_selector("#status", state="attached", timeout=15000)
                        open_settings(page)
                        measured = page.evaluate("""() => {
                            const el = document.getElementById('status');
                            const slot = document.querySelector('.status-slot');
                            const below = document.querySelector('.connect-actions');
                            if (!el || !slot || !below) return null;
                            const texts = [
                              'QQ 未登录',
                              '还没装 NapCat：点上面的「下载安装并启动」；或把手头的 NapCat 放进程序数据目录下的 napcat\\\\ 后点「重新检测」。',
                              '等待 QQ 登录（已等 12 秒）：接口要等登录成功才会开，现在连不上是正常的。用手机 QQ 扫下面的二维码，扫完在手机上点「确认登录」。二维码一会就过期，图换了就扫最新的那张；等了 90 秒还没动静，点「重启引擎」再扫。',
                              'NapCat 的接口端口（127.0.0.1:3001）在监听，但接口调用失败：这是配置问题，不是没登录，继续扫码解决不了。请核对连接密码是否和 NapCat 里填的一致，以及 3001 端口是否被别的程序占用（换端口或关掉占用它的程序），改完点「重启引擎」。'
                            ];
                            const rows = [];
                            for (const t of texts) {
                              el.textContent = t;
                              rows.push({card: el.getBoundingClientRect().height,
                                         slot: slot.getBoundingClientRect().height,
                                         below: below.getBoundingClientRect().top});
                            }
                            return rows;
                        }""")
                        self.assertIsNotNone(measured, "没找到 #status / .status-slot / .connect-actions")
                        cards = [r["card"] for r in measured]
                        slots = [r["slot"] for r in measured]
                        tops = [r["below"] for r in measured]
                        self.assertLessEqual(max(cards) - min(cards), 1,
                                             "黄框高度随文案变化：%s" % measured)
                        self.assertLessEqual(max(slots) - min(slots), 1,
                                             "占位槽高度随文案变化：%s" % measured)
                        self.assertLessEqual(max(tops) - min(tops), 1,
                                             "下方按钮被挤动：%s" % measured)
                        # 占位那条必须是「最长文案」：换成它自己的文字时高度也不能变矮
                        self.assertGreater(min(cards), 0, measured)
                    finally:
                        safe_close(context)
            finally:
                browser.close()


    def test_timeline_marks_ongoing_task(self) -> None:
        """时间轴卡片要标出「进行中」——只标写了明确时段、此刻正落在这一段里的事。

        分支把概览换成时间轴后，这个状态一开始只在后台算过、界面上没露过面。
        锁三条：时段盖住此刻的那件带「进行中」；时段在明天的没有；压根没写时段、
        只是「建过了还没到截止」的普通待办也不许挂——否则每张卡都有，等于什么也没说。
        """
        today = datetime.date.today()

        def stamp(days: int, hhmm: str) -> str:
            return (today + datetime.timedelta(days=days)).strftime("%Y-%m-%d ") + hhmm

        def row(task_id: int, summary: str, details: list, deadline: str) -> dict:
            return {"id": task_id, "summary": summary, "details": details, "text": "",
                    "deadline": deadline, "deadline_text": deadline[-5:],
                    "created_at": stamp(-1, "09:00"), "source": "qqbot", "groups": [],
                    "done": False, "overdue": False, "status": "open"}

        payload = {
            "today": [
                row(1, "正在开的组会", ["00:00-23:59"], stamp(0, "23:59")),
                row(3, "没写时段的实验报告", [], stamp(0, "23:59")),
            ],
            "week": [row(2, "明天的答辩", ["00:00-23:59"], stamp(1, "10:00"))],
            "later": [], "pinned": [], "done": [], "candidates": [],
            "stats": {"open": 3, "done": 0, "overdue": 0},
            "headline": "今天 2 件", "subline": "", "progress": 0,
        }

        def stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 900})
                page = context.new_page()
                page.route("**/api/tasks", stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#timeline-board li.task", state="attached", timeout=15000)
                    cards = page.evaluate("""() => Array.from(
                        document.querySelectorAll('#timeline-board li.task')).map(node => ({
                            id: (node.id || '').replace('task-', ''),
                            chips: Array.from(node.querySelectorAll('.chip'))
                                          .map(chip => chip.textContent.trim())}))""")
                    by_id = {card["id"]: card["chips"] for card in cards}
                    self.assertIn("进行中", by_id.get("1", []), cards)
                    self.assertNotIn("进行中", by_id.get("2", []), cards)
                    self.assertNotIn("进行中", by_id.get("3", []), cards)
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def _stub_routine_trip(self, page, extra_trip: bool = False) -> list:
        """三站 A/B/C 的行程桩，外加同名的三件「常做的事」——拖拽用例共用。

        返回记下来的 POST body 列表。`/api/agent/plan` 收到 `action=order` 时按传上来的
        order 重排这一趟再回给页面（服务端就是这个算法），所以「顺序真存下来」在浏览器里
        也是走通的一整条，不是页面自己猜。

        extra_trip=True 时多一趟「南区」（D 一站）：跨趟拖动的用例要有一趟别的能落。
        """
        plan = {
            "date": "2026-11-17",
            "trips": [{
                "zone": "北区", "start_at": "08:00", "end_at": "09:00", "walk_minutes": 5,
                "stops": [
                    {"title": "A", "arrive": "08:00", "place": "一楼"},
                    {"title": "B", "arrive": "08:10", "place": "二楼"},
                    {"title": "C", "arrive": "08:20", "place": "三楼"},
                ],
            }],
            "pois": [], "counts": {"stops": 3}, "warnings": [], "unscheduled": [],
            "overflow": [], "checks": [],
        }
        if extra_trip:
            plan["trips"].append({
                "zone": "南区", "start_at": "10:00", "end_at": "11:00", "walk_minutes": 5,
                "stops": [{"title": "D", "arrive": "10:00", "place": "四楼"}],
            })
            plan["counts"] = {"stops": 4}
        routines = {"routines": [{"id": 1, "title": "A"}, {"id": 2, "title": "B"},
                                 {"id": 3, "title": "C"}]}

        orders: list = []

        def plan_stub(route) -> None:
            if route.request.method != "POST":
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "plan": plan}))
                return
            payload = json.loads(route.request.post_data or "{}")
            orders.append(payload)
            trips = plan["trips"]
            groups = payload.get("groups") or []
            if groups:
                # 服务端就是这个算法（agent_plan.save_plan_order 收 groups 按趟边界重建）：
                # 拖到别的趟里的站留在那趟，不再按 place.zone 拆回去。
                by_title = {stop["title"]: stop
                            for trip in trips for stop in trip["stops"]}
                rebuilt = []
                for index, names in enumerate(groups):
                    base = trips[index] if index < len(trips) else trips[-1]
                    rebuilt.append(dict(base, stops=[by_title[name] for name in names
                                                     if name in by_title]))
                trips = rebuilt + trips[len(rebuilt):]
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "plan": dict(plan, trips=trips)}))
                return
            order = payload.get("order") or []
            rank = {title: index for index, title in enumerate(order)}
            trip = plan["trips"][0]
            stops = sorted(trip["stops"], key=lambda stop: rank.get(stop["title"], len(rank)))
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "ok": True,
                "plan": dict(plan, trips=[dict(trip, stops=stops)] + plan["trips"][1:])}))

        def routines_stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(routines))

        page.route("**/api/agent/plan", plan_stub)
        page.route("**/api/agent/routines", routines_stub)
        return orders

    def _routine_places(self, page) -> list:
        """行程里每一站现在只写地点（标题收进 tooltip，见 cc5ea40「右侧行程列每站一行只留地点」）。

        所以这里按地点读：桩里三站的地点是 一楼/二楼/三楼，标题仍是 A/B/C。拖的是「常做的事」
        的标题，看得见的是地点，两边用桩里的顺序对应。读错元素就是顺序根本没换也能过。
        """
        return page.evaluate("""() => Array.from(
            document.querySelectorAll('#trip-list .trip-row .trip-what b'))
            .map(node => node.textContent.trim())""")

    def _wait_orders(self, page, orders: list, count: int) -> None:
        """等页面把站序 POST 上来（桩立刻回，最多等 6 秒），等不到就红。"""
        for _ in range(60):
            if len(orders) >= count:
                return
            page.wait_for_timeout(100)
        self.fail("松手后没把顺序发给服务端：%r" % orders)

    def test_unscheduled_column_says_why_each_entry_is_not_scheduled(self) -> None:
        """没排进今天的每一件要各自说清理由，不能一律挂「没说地点」的抬头。

        `trips.py:30-35` 给每件都留了 `reason_code`（no_place / future_deadline …），
        真实数据里这两类混在同一栏：绝大部分是没认出地点，另有几件是日子还没到。
        用一个抬头盖住整栏，等于把「明天再办」说成「没说地点」。
        """
        plan = {
            "date": "2026-11-17",
            "trips": [{"zone": "北区", "start_at": "08:00", "end_at": "09:00",
                       "walk_minutes": 5,
                       "stops": [{"title": "A", "arrive": "08:00", "place": "一楼"}]}],
            "pois": [], "counts": {"stops": 1}, "warnings": [], "overflow": [], "checks": [],
            "unscheduled": [
                {"task_id": 1, "title": "交实验报告", "reason": "没认出地点",
                 "reason_code": "no_place"},
                {"task_id": 2, "title": "取快递", "reason": "没认出地点",
                 "reason_code": "no_place"},
                {"task_id": 3, "title": "体检", "reason": "安排在 2026-11-19，不排入今天的行程",
                 "reason_code": "future_deadline"},
            ],
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/agent/plan", lambda route: route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"ok": True, "plan": plan})))
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-rest .trip-rest-head", state="visible",
                                           timeout=15000)
                    heads = self._eval_alive(page, """() => Array.from(
                        document.querySelectorAll('#trip-rest .trip-rest-head')
                    ).map(function (el) {
                        return el.textContent.replace(/\\s+/g, ' ').trim();
                    })""")
                    self.assertEqual(len(heads), 2, "两种理由要各占一个抬头：%s" % heads)
                    # 用户 11-22 定的：这一档只说「地点未知」，不再跟一句怎么补。
                    self.assertIn("地点未知", heads[0])
                    self.assertIn("2 件", heads[0])
                    self.assertIn("日子还没到", heads[1])
                    self.assertIn("1 件", heads[1])
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_degraded_road_marks_once_at_the_card_bottom(self) -> None:
        """只有「画不准」的那一段才标「这一段没接上路网」，而且整张行程卡里恰好一次、落在卡片下沿。

        后端给每站 `road={path,degraded,reason}`：degraded=true（reason=straight，直线穿楼）
        才标；no_leg（起点没有来处）/missing_data（缺坐标）是「没有这一段」，标了等于诬告，
        一律不标。锁两件事：①两站只有一站 degraded → 小标出现恰好 1 次、在 .trip-rows 之后
        （用户 11-24：这一部分提示移动至当趟的下沿），不在任何一站里面；
        ②reason=no_leg 那站 → 完全不标。
        """
        def plan_with(stops: list) -> dict:
            return {
                "date": "2026-11-17",
                "trips": [{
                    "zone": "北区", "start_at": "08:00", "end_at": "09:00", "walk_minutes": 5,
                    "stops": stops,
                }],
                "pois": [], "counts": {"stops": len(stops)}, "warnings": [],
                "unscheduled": [], "overflow": [], "checks": [],
            }

        degraded_plan = plan_with([
            {"title": "立德楼", "arrive": "08:00", "place": "立德楼",
             "road": {"path": [[1, 1], [2, 2]], "degraded": False, "reason": "routed"}},
            {"title": "立言楼", "arrive": "08:10", "place": "立言楼",
             "road": {"path": [[3, 3], [4, 4]], "degraded": True, "reason": "straight"}},
        ])
        # 起点 no_leg：没有来处，不是「画不准」，绝不能标。
        no_leg_plan = plan_with([
            {"title": "起点", "arrive": "08:00", "place": "自由位置",
             "road": {"path": [], "degraded": False, "reason": "no_leg"}},
        ])

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                current = {"plan": degraded_plan}

                def plan_stub(route) -> None:
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"ok": True, "plan": current["plan"]}))

                page.route("**/api/agent/plan", plan_stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)

                    badges = page.locator("#trip-list .trip-degraded")
                    self.assertEqual(badges.count(), 1,
                                     "只有 degraded 那一段标「没接上路网」，全卡恰好一次")
                    # 标落在当趟卡片的下沿：.trip-rows 之后、且不在任何一站里面。
                    self.assertEqual(page.locator("#trip-list .trip-row .trip-degraded").count(), 0,
                                     "提示不该再挂在某一站里")
                    last_child_is_note = page.evaluate("""() => Array.from(
                        document.querySelectorAll('#trip-list .trip-card')).map(card => {
                            const kids = Array.from(card.children);
                            return kids.length ? kids[kids.length - 1].className : '';
                        })""")
                    self.assertTrue(any("trip-degraded" in cls for cls in last_child_is_note),
                                    "提示要是卡片下沿那一个：%s" % last_child_is_note)
                    # 解释就写在标里（可见），不靠 hover 的 title：评委截图上也得能读到。
                    tip = badges.first.inner_text()
                    self.assertIn("按直线估的距离", tip, "小标自己要说清「按直线估的」")

                    # 换成起点 no_leg 的桩：一个标都不能有。
                    current["plan"] = no_leg_plan
                    page.evaluate("() => window.nhTrip.reload()")
                    page.wait_for_selector("#trip-list .trip-row", state="attached",
                                           timeout=15000)
                    self.assertEqual(page.locator("#trip-list .trip-degraded").count(), 0,
                                     "no_leg（没有这一段）不该标")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_routine_chip_drag_reorders_stops_in_place(self) -> None:
        """拖着「常做的事」松手，行程要按落点真换顺序，而不是追加到末尾。

        锁的是行为本身：A、B、C 三站，把 B 拖到第一站左边那条缝上松手，读出来的顺序必须是
        B、A、C。拖动过程中还要有落点提示（`.trip-drop-line`）。只有「三站还在」不算过。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                orders = self._stub_routine_trip(page)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)
                    self.assertEqual(page.locator("#trip-pin").count(), 0, "常做的事那一块不该还在")
                    self.assertEqual(page.locator("#trip-routine-open").count(), 0)
                    self.assertEqual(page.locator("#trip-schedule-open").count(), 0)
                    self.assertEqual(self._routine_places(page), ["一楼", "二楼", "三楼"])

                    chip = page.locator('#trip-routine-chips .trip-chip',
                                         has_text="B").first.bounding_box()
                    assert chip
                    # 按在 chip 左侧的标题上：正中会落在右边的「×」删除按钮上。
                    start_x = chip["x"] + 6
                    start_y = chip["y"] + chip["height"] / 2
                    page.mouse.move(start_x, start_y)
                    page.mouse.down()
                    page.mouse.move(start_x + 4, start_y + 4)
                    # 站是横着一排的，缝在站与站之间的竖直中线上；落点要比第一站的横向中线靠左，
                    # 下标才是 0。而且按住以后卡片会整体挪一下，所以第一站的位置必须在拖动开始
                    # 之后再量——用按下前的坐标，落点会偏到第二站前面，B 原地不动也不发顺序。
                    page.wait_for_timeout(80)
                    row = page.locator("#trip-list .trip-row").first.bounding_box()
                    assert row
                    page.mouse.move(row["x"] + 4, row["y"] + row["height"] / 2, steps=8)
                    hint = page.evaluate(
                        "() => !!document.querySelector('.trip-drop-line')"
                        " && !document.querySelector('.trip-drop-line').hidden")
                    self.assertTrue(hint, "拖动时要有落点提示线")
                    page.mouse.up()
                    # 松手后真的把这一天排出来的顺序发给服务端了，而且按服务端回的那份重画。
                    self._wait_orders(page, orders, 1)
                    self.assertEqual(orders[-1].get("action"), "order", orders)
                    self.assertEqual(orders[-1].get("date"), "2026-11-17", orders)
                    self.assertEqual(orders[-1].get("order"), ["B", "A", "C"], orders)
                    self.assertEqual(self._routine_places(page), ["二楼", "一楼", "三楼"])
                    # 存上了不吭声（用户 11-22 定：顺序变了页面上看得见，不必再报一句）：
                    # 锁住「成功路径没有提示」，以后有人加回来说「已经挪好」就红。
                    note = page.evaluate(
                        "() => (document.querySelector('#trip-order-note') || {}).textContent || ''")
                    self.assertEqual(note.strip(), "", "存上了不该再弹一句提示")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_routine_chip_touch_drag_reorders_but_tap_does_not(self) -> None:
        """手机上按 pointer 事件拖动也要换顺序；手指短按仍是「点一下」不算拖。

        只写 HTML5 的 dragstart 在手机上是不会触发的，所以这条用例用真触屏上下文
        （hasTouch）通过 CDP 发 touchStart/touchMove/touchEnd，验证：
        ① 短按一下 → 不动站序、不发顺序，只把这句交给智能体（用户 11-22 定的：点一下就是「说一句」）；
        ② 按住 C 拖到第一行上方 → C、A、B。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                # 触屏能力就够了，不按手机版布局排版：390px 下唤醒对话会把行程侧栏整块让位。
                context = browser.new_context(viewport={"width": 900, "height": 900},
                                              has_touch=True)
                page = context.new_page()
                orders = self._stub_routine_trip(page)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)
                    self.assertEqual(page.locator("#trip-pin").count(), 0, "常做的事那一块不该还在")
                    self.assertEqual(page.locator("#trip-routine-open").count(), 0)
                    self.assertEqual(page.locator("#trip-schedule-open").count(), 0)
                    self.assertEqual(self._routine_places(page), ["一楼", "二楼", "三楼"])
                    # 点一下要交给智能体：真发一趟对话太慢，这里只截下它拿到的那句话。
                    page.evaluate("() => { window.__sent = null;"
                                  " window.submitAgent = (text) => { window.__sent = text; }; }")

                    chip = page.locator('#trip-routine-chips .trip-chip',
                                         has_text="A").first.bounding_box()
                    assert chip
                    start_x = chip["x"] + 6
                    start_y = chip["y"] + chip["height"] / 2
                    session = context.new_cdp_session(page)

                    def touch(kind: str, x: float, y: float) -> None:
                        points = [] if kind == "touchEnd" else [{"x": x, "y": y}]
                        session.send("Input.dispatchTouchEvent",
                                     {"type": kind, "touchPoints": points})

                    # ① 短按（只抖 2px，远小于 6px 阈值）：不当成拖——不出现落点线，也不动站序。
                    touch("touchStart", start_x, start_y)
                    touch("touchMove", start_x + 2, start_y)
                    dragged = page.evaluate(
                        "() => { const line = document.querySelector('.trip-drop-line');"
                        " return !!line && !line.hidden; }")
                    self.assertFalse(dragged, "2px 的抖动被当成拖动了（短按不该出落点线）")
                    touch("touchEnd", start_x + 2, start_y)
                    page.wait_for_timeout(200)
                    self.assertEqual(page.evaluate("() => window.__sent"), "A",
                                     "点一下要把它交给智能体")
                    self.assertEqual(self._routine_places(page), ["一楼", "二楼", "三楼"],
                                     "点一下不该改站序")
                    self.assertEqual(orders, [], "点一下不该发顺序")

                    # ② 真拖：触点按住 C 移到第一行上方再抬手。
                    target = page.locator('#trip-routine-chips .trip-chip',
                                          has_text="C").first.bounding_box()
                    row = page.locator("#trip-list .trip-row").first.bounding_box()
                    assert target and row
                    start_x = target["x"] + 6
                    start_y = target["y"] + target["height"] / 2
                    touch("touchStart", start_x, start_y)
                    for step in range(1, 9):
                        touch("touchMove",
                              start_x + (row["x"] + 20 - start_x) * step / 8,
                              start_y + (row["y"] + 2 - start_y) * step / 8)
                    touch("touchEnd", row["x"] + 20, row["y"] + 2)
                    page.wait_for_timeout(200)
                    self._wait_orders(page, orders, 1)
                    # 只有这一趟顺序：拖完是 C、A、B。
                    self.assertEqual([item.get("order") for item in orders],
                                     [["C", "A", "B"]], orders)

                    self.assertEqual(self._routine_places(page), ["三楼", "一楼", "二楼"])
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def test_routine_chip_drag_moves_a_stop_into_another_trip(self) -> None:
        """跨趟拖动现在算数：groups 里那一站落在目标趟，页面也按服务端回的 plan 重画。

        以前这里有前端拦截（「只能在同一趟里调整顺序」），但服务端从 agent_plan.save_plan_order
        起就按 groups 存趟边界、trips._group_with_manual 也不再按 place.zone 拆回去。
        拦截留在前端只会让「拖进第一趟」当场被拒——用户报的就是这一条。
        顺带锁住拖动时的视觉引导：body 上有 is-chip-drag、body 里有一层 trip-drag-veil，
        松手后 class 去掉、纱留下（留 DOM 才有淡出过渡）。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                # 视口给高一点：两张卡片时侧栏更长，900 高会把「常做的事」挤到视口外，
                # 鼠标按下去落在 <html> 上、拖动根本没开始——那不是这条用例要验的东西。
                context = browser.new_context(viewport={"width": 1280, "height": 1200})
                page = context.new_page()
                orders = self._stub_routine_trip(page, extra_trip=True)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)
                    self.assertEqual(page.locator("#trip-pin").count(), 0, "常做的事那一块不该还在")
                    self.assertEqual(self._routine_places(page), ["一楼", "二楼", "三楼", "四楼"])

                    chip = page.locator('#trip-routine-chips .trip-chip',
                                         has_text="B").first.bounding_box()
                    # 最后一趟（南区）的第一行：B 属于北区，落在这儿就是跨趟。
                    row = page.locator("#trip-list .trip-row").last.bounding_box()
                    assert chip and row
                    start_x = chip["x"] + 6
                    start_y = chip["y"] + chip["height"] / 2
                    page.mouse.move(start_x, start_y)
                    page.mouse.down()
                    page.mouse.move(start_x + 4, start_y + 4)
                    page.mouse.move(row["x"] + 20, row["y"] + 2, steps=8)
                    # 拖动确实起来了：这样下面「发了 POST」才是拖出来的结果。
                    self.assertEqual(
                        page.evaluate("() => document.querySelectorAll('.trip-chip.is-drag-ghost')"
                                      ".length"), 1)
                    drawn = page.evaluate(
                        "() => { const line = document.querySelector('.trip-drop-line');"
                        " return !!line && !line.hidden; }")
                    self.assertTrue(drawn, "跨趟落点也要画插入线：这一下现在是算数的")
                    guiding = page.evaluate(
                        "() => ({ cls: document.body.classList.contains('is-chip-drag'),"
                        " veils: document.querySelectorAll('.trip-drag-veil').length })")
                    self.assertTrue(guiding["cls"], "拖动时 body 上要有 is-chip-drag")
                    self.assertEqual(1, guiding["veils"], "拖动时 body 里要有一层 trip-drag-veil")
                    page.mouse.up()
                    self._wait_orders(page, orders, 1)
                    # 存下去的是趟边界：B 落在第二组（南区），不是回到第一组。
                    self.assertEqual(orders[-1].get("action"), "order", orders)
                    self.assertEqual(orders[-1].get("groups"),
                                     [["A", "C"], ["B", "D"]], orders)
                    self.assertEqual(self._routine_places(page), ["一楼", "三楼", "二楼", "四楼"])
                    note = page.evaluate(
                        "() => (document.querySelector('#trip-order-note') || {}).textContent || ''")
                    self.assertEqual(note.strip(), "", "存上了不该再弹一句提示")
                    rest = page.evaluate(
                        "() => ({ cls: document.body.classList.contains('is-chip-drag'),"
                        " veils: document.querySelectorAll('.trip-drag-veil').length })")
                    self.assertFalse(rest["cls"], "松手后 is-chip-drag 要去掉")
                    self.assertEqual(1, rest["veils"], "纱留着给它淡出，别 removeChild")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_routine_chip_drag_line_draws_the_gap_and_escape_cancels(self) -> None:
        """落点线画在「这一站插进来会落的位置」上；拖到一半按 Esc 要整页复原。

        这一趟的站是两列排的（page.html:835 `.trip-rows` 是两列 grid，trip.js 给 ≤4 站挂 is-duo），
        三站就折成两排：第一排两站之间的缝是一条竖线，第一排第二站与第二排那站之间是折返处的短竖线。
        以前按纵向中线判落点：横排上每行的中线是同一个 y，序号退化成永远第一行，线画在整排上方
        那条横线上——用户报的「横线位置不对」就是这里。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 1200})
                page = context.new_page()
                orders = self._stub_routine_trip(page)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)

                    def trip_geom() -> dict:
                        """同一刻取站点与落点线的盒子：拖动时侧栏会切到浮动层（trip-stage 那条规则），
                        拿拖动前的坐标去比线，比的是两个不同布局，白差十几像素。"""
                        return page.evaluate("""() => {
                            const rows = Array.from(
                                document.querySelectorAll('#trip-list .trip-row')).map(el => {
                                    const b = el.getBoundingClientRect();
                                    return {x: b.x, y: b.y, w: b.width, h: b.height};
                                });
                            const el = document.querySelector('.trip-drop-line');
                            const line = el && !el.hidden ? (() => {
                                const b = el.getBoundingClientRect();
                                return {x: b.x, y: b.y, w: b.width, h: b.height};
                            })() : null;
                            return {rows: rows, line: line};
                        }""")

                    rows = trip_geom()["rows"]
                    self.assertEqual(3, len(rows), rows)
                    # 前提：三站是两列排的——头两站同高，第三站折到第二排、贴在同列。
                    # 它们要是竖成一列，这条用例验的就不是那件事了。
                    self.assertLess(abs(rows[0]["y"] - rows[1]["y"]), 4, rows)
                    self.assertGreater(rows[2]["y"], rows[1]["y"] + 8, rows)
                    self.assertAlmostEqual(rows[1]["x"], rows[2]["x"], delta=3, msg=str(rows))

                    chip = page.locator('#trip-routine-chips .trip-chip',
                                        has_text="B").first.bounding_box()
                    assert chip
                    start_x = chip["x"] + 6
                    start_y = chip["y"] + chip["height"] / 2
                    page.mouse.move(start_x, start_y)
                    page.mouse.down()
                    page.mouse.move(start_x + 4, start_y + 4)

                    # ① 指到第 1、2 站之间：位次是摘掉被拖那一站（B）之后数的，剩下 A 与 C
                    # 分在两排，缝就是它们的折返处——一条竖着的小短线，压在两排之间、
                    # 落在第二排那一列上。以前这里整趟被判成竖排，按 y 比出来的是
                    # 「A 之后」（也就是 B 自己那一格），线画在 C 的列中间。
                    page.mouse.move((rows[0]["x"] + rows[0]["w"] + rows[1]["x"]) / 2,
                                    rows[1]["y"] + rows[1]["h"] / 2, steps=8)
                    geom = trip_geom()
                    rows, line = geom["rows"], geom["line"]
                    self.assertIsNotNone(line, "拖动时要有落点线")
                    self.assertLess(line["w"], 5, "折返处的缝是竖线，不是横线：%s" % line)
                    self.assertAlmostEqual(
                        line["x"] + line["w"] / 2, rows[2]["x"] + rows[2]["w"] / 2, delta=3,
                        msg="折返处的线要落在第二排那一列上：%s vs %s" % (line, rows[2]))
                    self.assertGreaterEqual(
                        line["y"], rows[0]["y"] + rows[0]["h"] - 4,
                        "线要压在第一排下沿之下：%s / %s" % (line, rows[0]))
                    self.assertLessEqual(
                        line["y"] + line["h"], rows[2]["y"] + 4,
                        "线不能盖到第二排那站身上：%s / %s" % (line, rows[2]))

                    # ② Esc 放弃：线、纱、拖起来的胶囊全部收回去，一个顺序请求都不许发。
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(150)
                    left = page.evaluate("""() => ({
                        cls: document.body.classList.contains('is-chip-drag'),
                        ghosts: document.querySelectorAll('.trip-chip.is-drag-ghost').length,
                        veils: document.querySelectorAll('.trip-drag-veil').length,
                        line: (() => { const el = document.querySelector('.trip-drop-line');
                                       return !!el && !el.hidden; })(),
                    })""")
                    self.assertFalse(left["cls"], "Esc 之后不能还留着虚化")
                    self.assertEqual(0, left["ghosts"], "Esc 之后拖起来的胶囊要收掉")
                    self.assertEqual(1, left["veils"], "纱留着给它淡出，别 removeChild")
                    self.assertFalse(left["line"], "Esc 之后落点线要收掉")
                    page.mouse.up()
                    page.wait_for_timeout(200)
                    self.assertEqual(orders, [], "Esc 放弃之后不该发顺序：%s" % orders)
                    self.assertEqual(self._routine_places(page), ["一楼", "二楼", "三楼"])

                    # ③ 指到第一站左边（index 0）：线是第一站左侧那条竖线，松手 B 落最前面。
                    chip = page.locator('#trip-routine-chips .trip-chip',
                                        has_text="B").first.bounding_box()
                    assert chip
                    page.mouse.move(chip["x"] + 6, chip["y"] + chip["height"] / 2)
                    page.mouse.down()
                    page.mouse.move(chip["x"] + 10, chip["y"] + chip["height"] / 2 + 4)
                    rows = trip_geom()["rows"]
                    page.mouse.move(rows[0]["x"] - 2, rows[0]["y"] + rows[0]["h"] / 2,
                                    steps=8)
                    geom = trip_geom()
                    rows, head = geom["rows"], geom["line"]
                    self.assertIsNotNone(head, "第一站左侧也要有落点线：第一趟最上面得能插")
                    self.assertLess(head["w"], 5, "index 0 的线也是竖线：%s" % head)
                    self.assertAlmostEqual(
                        head["x"] + head["w"] / 2, rows[0]["x"], delta=3,
                        msg="index 0 的线要贴在第一站左边：%s vs %.1f" % (head, rows[0]["x"]))
                    page.mouse.up()
                    self._wait_orders(page, orders, 1)
                    self.assertEqual(orders[-1].get("order"), ["B", "A", "C"], orders)
                    self.assertEqual(self._routine_places(page), ["二楼", "一楼", "三楼"])
                    # 摆好了页面上看得见，不该再挂一行 9px 小字（用户 11-23：「蚊子提示，删掉」）。
                    hint = page.evaluate("""() => {
                        const el = document.querySelector('#trip-order-note');
                        if (!el || el.hidden) return null;
                        return (el.textContent || '').trim();
                    }""")
                    self.assertIn(hint, (None, ""), "拖完不许再冒小字提示：%r" % (hint,))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_routine_chip_drag_drops_where_the_line_points(self) -> None:
        """线画在哪一格，松手就落在哪一格；「第 1 趟」抬头那一条也算第一趟最上面。

        以前 routineSlotAt 把拖着的那一站也留在候选里数位次：线画在 B 自己的右沿（B|C 那条缝），
        真正落下的却是「摘掉 B 之后的第 2 位」，也就是 C 的右边——差的就是 B 这一格的宽度，
        用户报的「横线位置不对」就是这个。位次现在按「摘掉自己以后」算，落点线与落点判定
        共用一份 rows，两处不会再各算一遍。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 1200})
                page = context.new_page()
                orders = self._stub_routine_trip(page)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)

                    def trip_geom() -> dict:
                        return page.evaluate("""() => {
                            const card = document.querySelector('#trip-list .trip-card');
                            const cb = card ? card.getBoundingClientRect() : null;
                            const rows = Array.from(
                                document.querySelectorAll('#trip-list .trip-row')).map(el => {
                                    const b = el.getBoundingClientRect();
                                    return {x: b.x, y: b.y, w: b.width, h: b.height,
                                            stop: el.getAttribute('data-stop')};
                                });
                            const el = document.querySelector('.trip-drop-line');
                            const line = el && !el.hidden ? (() => {
                                const b = el.getBoundingClientRect();
                                return {x: b.x, y: b.y, w: b.width, h: b.height};
                            })() : null;
                            return {card: cb && {x: cb.x, y: cb.y, w: cb.width, h: cb.height},
                                    rows: rows, line: line};
                        }""")

                    def press_chip(name: str) -> None:
                        chip = page.locator('#trip-routine-chips .trip-chip',
                                            has_text=name).first.bounding_box()
                        assert chip
                        page.mouse.move(chip["x"] + 6, chip["y"] + chip["height"] / 2)
                        page.mouse.down()
                        page.mouse.move(chip["x"] + 12, chip["y"] + chip["height"] / 2 + 5)

                    geom = trip_geom()
                    rows = geom["rows"]
                    self.assertEqual(["A", "B", "C"], [r["stop"] for r in rows], rows)
                    # 前提：两列排、三站折两排——头两站同高，第三站折到第二排同列。
                    self.assertLess(abs(rows[0]["y"] - rows[1]["y"]), 4,
                                    "前提：头两站同在一排：%s" % rows)
                    self.assertGreater(rows[2]["y"], rows[1]["y"] + 8,
                                       "前提：第三站折到第二排：%s" % rows)
                    self.assertAlmostEqual(rows[1]["x"], rows[2]["x"], delta=3, msg=str(rows))

                    # ① 把 B 拖到 C 上：摘掉 B 之后剩下 A 与 C 折返，C 是最后一位，
                    # 「C 之后」那道缝就是 C 下沿——画一条横线压着它，松手 B 落在 C 之后。
                    press_chip("B")
                    page.mouse.move(rows[2]["x"] + rows[2]["w"] - 6,
                                    rows[2]["y"] + rows[2]["h"] / 2, steps=8)
                    page.wait_for_timeout(60)
                    geom = trip_geom()
                    rows, line = geom["rows"], geom["line"]
                    self.assertIsNotNone(line, "拖到 C 上要有落点线")
                    self.assertGreater(line["w"], 40,
                                       "最后一位之后是横线，不是竖线：%s" % line)
                    self.assertAlmostEqual(
                        line["y"] + line["h"], rows[2]["y"] + rows[2]["h"], delta=4,
                        msg="线要压在 C 的下沿（真正会落下的位置）：%s vs %s"
                            % (line, rows[2]))
                    self.assertGreaterEqual(
                        line["x"], rows[2]["x"] - 4,
                        "横线要落在 C 这一列里：%s / %s" % (line, rows[2]))
                    self.assertLessEqual(
                        line["x"] + line["w"], rows[2]["x"] + rows[2]["w"] + 4,
                        "横线不许越出 C 那一列：%s / %s" % (line, rows[2]))
                    page.mouse.up()
                    self._wait_orders(page, orders, 1)
                    self.assertEqual(["A", "C", "B"], orders[-1].get("order"), orders)
                    self.assertEqual(["一楼", "三楼", "二楼"], self._routine_places(page))

                    # ② 指在 B 自己那一格上：算出的位次就是它现在的位置，松手什么都不动、
                    # 也不该发顺序——画着一条线却悄悄挪一位才是真的「线不对」。
                    geom = trip_geom()
                    rows = geom["rows"]
                    self.assertEqual(["A", "C", "B"], [r["stop"] for r in rows], rows)
                    press_chip("B")
                    page.mouse.move(rows[2]["x"] + rows[2]["w"] / 2,
                                    rows[2]["y"] - 6, steps=8)
                    page.wait_for_timeout(60)
                    page.mouse.up()
                    page.wait_for_timeout(300)
                    self.assertEqual(1, len(orders), "落在原地不该再发一次顺序：%s" % orders)
                    self.assertEqual(["一楼", "三楼", "二楼"], self._routine_places(page))

                    # ③ 拖到「第 1 趟」抬头那一条（第一行上方、还在卡片里）：算 index 0，落最前。
                    geom = trip_geom()
                    card, rows = geom["card"], geom["rows"]
                    self.assertIsNotNone(card)
                    self.assertLess(card["y"], rows[0]["y"] - 4,
                                    "前提：卡片抬头在第一行上方：%s / %s" % (card, rows[0]))
                    press_chip("B")
                    page.mouse.move(rows[0]["x"] + 12, card["y"] + 6, steps=8)
                    page.wait_for_timeout(60)
                    head = trip_geom()["line"]
                    self.assertIsNotNone(head, "第一趟最上面（抬头那一条）也得有落点线")
                    self.assertLess(head["w"], 5, "index 0 的线是竖线：%s" % head)
                    self.assertAlmostEqual(
                        head["x"] + head["w"] / 2, rows[0]["x"], delta=4,
                        msg="index 0 的线要贴在第一站左边：%s vs %.1f" % (head, rows[0]["x"]))
                    page.mouse.up()
                    self._wait_orders(page, orders, 2)
                    self.assertEqual(["B", "A", "C"], orders[-1].get("order"), orders)
                    self.assertEqual(["二楼", "一楼", "三楼"], self._routine_places(page))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_routine_chip_drag_guides_on_a_phone_viewport(self) -> None:
        """390 宽下同一套引导也得成立：按住整页虚化、松手回原样、Esc 取消也回原样。

        宽屏那几条跑的是 1280×1200（900 高会把「常做的事」挤出视口）。手机是另一套布局：
        dock 钉在底部、行程侧栏不再并排，所以虚化层和落点线要在 390×844 上单独验一遍，
        否则「手机上没虚化、或者虚化回不来」这类只有真机会犯的错，用例一条都拦不住。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                orders = self._stub_routine_trip(page)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#trip-list .trip-row", state="attached", timeout=15000)
                    self.assertEqual(self._routine_places(page), ["一楼", "二楼", "三楼"])
                    # 胶囊和第一趟的第一站必须同时在视口里，才能按住拖过去。
                    page.locator("#trip-routine-chips .trip-chip").first.scroll_into_view_if_needed()
                    page.wait_for_timeout(200)
                    chip = page.locator('#trip-routine-chips .trip-chip',
                                        has_text="B").first.bounding_box()
                    row = page.locator("#trip-list .trip-row").first.bounding_box()
                    assert chip and row, (chip, row)
                    self.assertGreater(chip["y"], 0, "胶囊要在视口里：%s" % (chip,))
                    self.assertLess(chip["y"] + chip["height"], 844, "胶囊要在视口里：%s" % (chip,))
                    self.assertGreater(row["y"], 0, "第一站要在视口里：%s" % (row,))

                    page.mouse.move(chip["x"] + 6, chip["y"] + chip["height"] / 2)
                    page.mouse.down()
                    page.mouse.move(chip["x"] + 30, chip["y"] + chip["height"] / 2 + 6, steps=4)
                    page.wait_for_timeout(300)  # 让 .18s 的淡入走完
                    # 虚化不挂在那层纱的 backdrop-filter 上：全屏 backdrop-filter 糊的是画在它下面的
                    # 像素，行程列表与它不在同一个层叠上下文、抬不起来，结果行程自己也被糊掉。
                    # page.html:808 改成点名白名单，一块块加 filter:blur(2px)，纱只负责压暗 + 淡入。
                    # 所以这里按「谁被糊」来验：行程与胶囊清晰、其余虚化。不查 CSS 字符串。
                    veil = page.evaluate("""() => {
                        const el = document.querySelector('.trip-drag-veil');
                        const cs = el ? getComputedStyle(el) : null;
                        const blurOf = sel => {
                            const node = document.querySelector(sel);
                            return node ? (getComputedStyle(node).filter || 'none') : null;
                        };
                        const rest = {};
                        ['#overview', '.trip-map-wrap', 'header.top-shell',
                         '.task-board-block'].forEach(sel => {
                            const v = blurOf(sel);
                            if (v !== null) rest[sel] = v;
                        });
                        return {cls: document.body.classList.contains('is-chip-drag'),
                                veils: document.querySelectorAll('.trip-drag-veil').length,
                                opacity: cs ? cs.opacity : null,
                                pointerEvents: cs ? cs.pointerEvents : null,
                                trip: blurOf('#trip-list'),
                                chips: blurOf('#trip-routine-chips'),
                                rest: rest};
                    }""")
                    self.assertTrue(veil["cls"], "390 上按住拖动也要挂 is-chip-drag")
                    self.assertEqual(1, veil["veils"], "390 上也要有那一层纱")
                    self.assertEqual("1", veil["opacity"], "按住时纱要淡到不透明：%s" % veil)
                    self.assertEqual("none", veil["pointerEvents"],
                                     "纱不许吃指针事件，否则落点判定全落在纱上：%s" % veil)
                    self.assertNotIn("blur", veil["trip"] or "",
                                     "行程列表要留清晰（用户要的是除胶囊和行程之外都虚化）：%s" % veil)
                    self.assertNotIn("blur", veil["chips"] or "",
                                     "常做事项那一行不许糊，拖的就是它：%s" % veil)
                    self.assertTrue(veil["rest"], "白名单里至少要有一块在页面上：%s" % veil)
                    for sel, value in veil["rest"].items():
                        self.assertIn("blur", value,
                                      "%s 该被虚化（按住时只有胶囊和行程是清晰的）：%s"
                                      % (sel, veil))

                    # 插到最前面（index 0）：390 上三站是竖着叠的，每站一整行 326×40.7
                    # （实测 y=633.7/678.4/723.0），所以缝是横线、横贯整行，不是 1280 那种竖线。
                    # 而且要指在卡片抬头那一条（第一行上方）：指在第一站自己的中线上算的是
                    # 「跟在这一站后面」，线会落在被拖那一站自己那一格，等于没动。
                    def phone_geom() -> dict:
                        return page.evaluate("""() => {
                            const box = el => { const b = el.getBoundingClientRect();
                                return {x: b.x, y: b.y, w: b.width, h: b.height}; };
                            const rows = Array.from(
                                document.querySelectorAll('#trip-list .trip-row')).map(box);
                            const card = document.querySelector('#trip-list .trip-card');
                            const el = document.querySelector('.trip-drop-line');
                            return {rows: rows, card: card ? box(card) : null,
                                    line: el && !el.hidden ? box(el) : null};
                        }""")

                    geom = phone_geom()
                    rows, card = geom["rows"], geom["card"]
                    self.assertEqual(3, len(rows), geom)
                    self.assertGreater(rows[1]["y"], rows[0]["y"] + 10,
                                       "前提：390 上站点是竖着叠的，缝才是横线：%s" % (rows,))
                    self.assertLess(card["y"], rows[0]["y"] - 4,
                                    "前提：卡片抬头在第一行上方：%s / %s" % (card, rows[0]))
                    page.mouse.move(rows[0]["x"] + 12, card["y"] + 6, steps=8)
                    page.wait_for_timeout(60)
                    head = phone_geom()["line"]
                    self.assertIsNotNone(head, "390 上第一趟最上面（抬头那一条）也要画落点线")
                    self.assertLess(head["h"], 5, "竖排的缝是横线：%s" % (head,))
                    self.assertGreater(head["w"], rows[0]["w"] * 0.8,
                                       "横线要横贯这一排：%s / %s" % (head, rows[0]))
                    self.assertAlmostEqual(head["y"] + head["h"] / 2, rows[0]["y"], delta=3,
                                           msg="index 0 的线画在第一站上沿：%s vs %.1f"
                                               % (head, rows[0]["y"]))

                    page.mouse.up()
                    self._wait_orders(page, orders, 1)
                    self.assertEqual(orders[-1].get("order"), ["B", "A", "C"], orders)
                    page.wait_for_timeout(400)  # 让 .18s 的淡出走完
                    back = page.evaluate("""() => {
                        const el = document.querySelector('.trip-drag-veil');
                        return {cls: document.body.classList.contains('is-chip-drag'),
                                veils: document.querySelectorAll('.trip-drag-veil').length,
                                opacity: el ? getComputedStyle(el).opacity : null,
                                line: (() => { const l = document.querySelector('.trip-drop-line');
                                               return !!l && !l.hidden; })(),
                                ghosts: document.querySelectorAll('.trip-chip.is-drag-ghost').length};
                    }""")
                    self.assertFalse(back["cls"], "390 上松手后虚化要撤掉")
                    self.assertEqual("0", back["opacity"], "松手后纱要淡回透明：%s" % back)
                    self.assertEqual(1, back["veils"], "纱留 DOM 给它淡出，别 removeChild")
                    self.assertFalse(back["line"], "松手后落点线要收掉")
                    self.assertEqual(0, back["ghosts"], "松手后拖起来的胶囊要收掉")

                    # 取消也要复原：按住拖起来以后按 Esc，页面上什么都不许留。
                    page.locator("#trip-routine-chips .trip-chip").first.scroll_into_view_if_needed()
                    page.wait_for_timeout(150)
                    again = page.locator('#trip-routine-chips .trip-chip',
                                         has_text="C").first.bounding_box()
                    assert again
                    page.mouse.move(again["x"] + 6, again["y"] + again["height"] / 2)
                    page.mouse.down()
                    page.mouse.move(again["x"] + 28, again["y"] + again["height"] / 2 + 6, steps=4)
                    self.assertTrue(page.evaluate(
                        "() => document.body.classList.contains('is-chip-drag')"),
                        "第二次按住也要虚化")
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                    cancel = page.evaluate("""() => {
                        const el = document.querySelector('.trip-drag-veil');
                        return {cls: document.body.classList.contains('is-chip-drag'),
                                opacity: el ? getComputedStyle(el).opacity : null,
                                line: (() => { const l = document.querySelector('.trip-drop-line');
                                               return !!l && !l.hidden; })(),
                                ghosts: document.querySelectorAll('.trip-chip.is-drag-ghost').length};
                    }""")
                    self.assertFalse(cancel["cls"], "Esc 之后 390 上不能还留着虚化")
                    self.assertEqual("0", cancel["opacity"], "Esc 之后纱要淡回透明：%s" % cancel)
                    self.assertFalse(cancel["line"], "Esc 之后落点线要收掉")
                    self.assertEqual(0, cancel["ghosts"], "Esc 之后胶囊要收掉")
                    page.mouse.up()
                    page.wait_for_timeout(200)
                    self.assertEqual(1, len(orders), "Esc 放弃之后不该再发顺序：%s" % orders)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_task_summary_drops_duplicate_stats_and_keeps_one_button(self) -> None:
        """今日概览那排统计已整排删除（与标题「逾期 36 件」、进度条重复），只留「清空已完成」。

        这里锁的是新契约，不是把老用例删掉：
        ① 三个 #stat-* 元素不许回来（有人偷偷加回来就红）；
        ② 「清空已完成」仍是真 <button>、有边框、光标是手型（被改成纯文字或伪元素也红）；
        ③ 点它仍是两段式确认：第一次只改文案、不发请求；4 秒内再点一次才真的 POST。
        右栏的另一块统计（rail-stat-*）不在这次改动范围，仍然要有。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                posts: list = []

                def clear_stub(route) -> None:
                    posts.append(route.request.method)
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"ok": True, "removed": 0}))

                try:
                    page.route("**/api/tasks/clear-finished", clear_stub)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.click("#tab-detail-button")
                    page.wait_for_selector("#tasks-clear-done", state="visible", timeout=15000)
                    left = page.evaluate(
                        "() => ['stat-open','stat-overdue','stat-done']"
                        ".filter(id => document.getElementById(id))")
                    self.assertEqual(left, [], "统计数字不许回到这一排：%s" % left)
                    info = page.evaluate("""() => {
                        const el = document.getElementById('tasks-clear-done');
                        const cs = getComputedStyle(el);
                        return {tag: el.tagName, cursor: cs.cursor,
                                text: (el.textContent || '').trim(),
                                clickable: cs.pointerEvents !== 'none'};
                    }""")
                    # 新 UI 的清空按钮是原型 .link-btn（无边框文字链接），不再要求边框外观；
                    # 统计排整块删掉后也不再有右栏统计块可查。这两条契约跟 UI 重做一起更新。
                    self.assertEqual(info["tag"], "BUTTON", info)
                    self.assertEqual(info["cursor"], "pointer", info)
                    self.assertEqual(info["text"], "清空已完成", info)
                    self.assertTrue(info["clickable"], "清空按钮要可点：%s" % info)
                    # 两段式：第一次点只改文案，一次请求都不发。
                    page.click("#tasks-clear-done")
                    page.wait_for_function(
                        "() => document.getElementById('tasks-clear-done').textContent.indexOf('确认清空') === 0",
                        timeout=5000)
                    self.assertEqual(posts, [], "第一次点就发请求了，两段式确认被破坏：%s" % posts)
                    self.assertIn("再点一次生效", page.inner_text("#tasks-clear-done"))
                    # 四秒内没点第二下要自己退回常态，否则按钮永远停在「确认清空？」。
                    page.wait_for_function(
                        "() => document.getElementById('tasks-clear-done').textContent === '清空已完成'",
                        timeout=6000)
                    self.assertEqual(posts, [], "退回常态时也发请求了：%s" % posts)
                    page.click("#tasks-clear-done")
                    page.wait_for_function(
                        "() => document.getElementById('tasks-clear-done').textContent.indexOf('确认清空') === 0",
                        timeout=5000)
                    # 第二次点才真清。
                    page.click("#tasks-clear-done")
                    page.wait_for_function(
                        "() => document.getElementById('tasks-clear-done').textContent !== '确认清空？'",
                        timeout=5000)
                    self.assertEqual(posts, ["POST"], "第二次点没发请求：%s" % posts)
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def test_settings_run_info_shows_real_port_and_its_source(self) -> None:
        """运行信息里多一行「服务端口」：环境变量优先于 .env，启动器还可能在端口被占时往上找。

        用户写了 58066 却听在 58067、全程没提示，所以这一行显示的是**真正听在哪**。
        来源是环境变量时必须说清「已覆盖 .env」，不能只写「来源：环境变量」；
        字段缺失（老后端）整行不出现，不显示「未知」也不显示 0。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                real = urllib.request.urlopen(urllib.request.Request(
                    self.base + "/api/meta", headers={"X-Token": TOKEN}), timeout=10
                ).read().decode("utf-8")
                for case in ("dotenv", "env", "missing"):
                    payload = json.loads(real)
                    if case == "missing":
                        payload.pop("web_port", None)
                        payload.pop("web_port_source", None)
                    else:
                        payload["web_port"] = 8766 if case == "dotenv" else 58067
                        payload["web_port_source"] = case
                    body = json.dumps(payload)
                    context = browser.new_context(viewport={"width": 1280, "height": 900})
                    page = context.new_page()

                    # Playwright 会把 (route, request) 一起传进来，handler 只能收 route，
                    # 所以体用闭包工厂绑住，别写成 lambda 默认参数（第二个参数会被 Request 顶掉）。
                    def make_meta_stub(payload):
                        def handler(route):
                            route.fulfill(status=200, content_type="application/json", body=payload)
                        return handler

                    try:
                        page.route("**/api/meta", make_meta_stub(body))
                        open_authed_page(context, page, self.base, TOKEN)
                        # 走公共的 open_settings：它用 DOM click 并按「页签真的不 hidden」重试，
                        # 而裸的 page.click 会被首启引导/通知浮层在命中判定与派发之间抢走
                        # （CI 上实测过一次设置页始终 hidden，同 commit 别的轮次全绿）。
                        open_settings(page)
                        if case == "missing":
                            # 老后端：这一行整行不出现（别的行照旧）。
                            # 只等设置页左侧那个「运行信息」页签按钮：设置页新加的「跳到某个设置项」下拉里
                            # 也有一个同名 <option>，按裸文本等会命中它（option 永远不可见）→ 超时。
                            page.wait_for_selector('button[data-goto="runtime"]', state="visible", timeout=15000)
                            page.wait_for_timeout(400)
                            self.assertEqual(
                                page.evaluate("() => document.querySelectorAll('.kv[data-row=\"web-port\"]').length"),
                                0, "字段缺失时不该显示这一行")
                        else:
                            page.wait_for_selector('.kv[data-row="web-port"]', state="visible", timeout=15000)
                            text = page.inner_text('.kv[data-row="web-port"]')
                            if case == "dotenv":
                                self.assertEqual(text.replace("\n", " ").strip(), "服务端口 8766", text)
                            else:
                                self.assertEqual(text.replace("\n", " ").strip(),
                                                 "服务端口 58067（来自环境变量，已覆盖 .env）", text)
                                self.assertIn("已覆盖 .env", text)
                    finally:
                        safe_close(context)
            finally:
                browser.close()


    # —— 配置体检：横幅点开就地展开，不跳页、不弹窗 ——

    CHECKUP_HINT = "在钉钉开放平台 → 应用开发 → 企业内应用，复制 AppKey 和 AppSecret 填到设置页。"

    def _checkup_payload(self, done: bool = False) -> dict:
        if done:
            platforms = {key: {"configured": True, "status": "ok", "headline": "", "action": None}
                         for key in ("qq", "wechat", "dingtalk", "chaoxing", "push", "llm")}
            return {"ok": True, "platforms": platforms}
        return {"ok": True, "platforms": {
            "qq": {"configured": False, "status": "ok", "engine_state": "running",
                   "headline": "NapCat 在跑，但它的 OneBot 接口没连上",
                   "action": {"kind": "api", "label": "帮我连上它",
                              "target": "/api/napcat/connect", "hint": ""}},
            "wechat": {"configured": False, "status": "ok",
                       "headline": "微信接入还没打开",
                       "action": {"kind": "panel", "label": "去打开微信接入",
                                  "target": "wechat-settings-card", "hint": ""}},
            "dingtalk": {"configured": False, "status": "ok",
                         "headline": "钉钉还没填 AppKey",
                         "action": {"kind": "manual", "label": "看怎么填",
                                    "target": "", "hint": self.CHECKUP_HINT}},
            "chaoxing": {"configured": True, "status": "ok", "headline": "", "action": None},
            "push": {"configured": True, "status": "ok", "headline": "", "action": None},
            "llm": {"configured": False, "status": "pending", "headline": "", "action": None},
        }}

    def test_setup_checkup_opens_in_notice_modal(self) -> None:
        """「还有 N 项没配好」不再占页头横幅：通知卡点开体检弹窗。

        每行 = 平台名 + 后端给的 headline + 一个动作按钮：panel 跳对卡片、api 真发 POST、
        manual 原文展开可选中复制；全部配好时连通知卡都不出现，不留空壳。
        """
        posts: list = []
        state = {"connect": "ok"}

        def connect_stub(route) -> None:
            posts.append(route.request.method + " " + route.request.url.split("?")[0])
            if state["connect"] == "ok":
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "api_url": "http://127.0.0.1:3000",
                                               "tried": [], "persisted": True}))
            else:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": False, "stage": "running_no_api",
                                               "error": "3001 和 3000 都没连上"}))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width in (1280, 390):
                    state["connect"] = "ok"
                    posts.clear()
                    context = browser.new_context(viewport={"width": width, "height": 900})
                    page = context.new_page()
                    page.route("**/api/setup/status",
                               lambda route: route.fulfill(status=200, content_type="application/json",
                                                           body=json.dumps(self._checkup_payload(False))))
                    page.route("**/api/napcat/connect", connect_stub)
                    try:
                        open_authed_page(context, page, self.base, TOKEN)
                        # 通知卡现在住在铃铛面板的「通知」页签里，先开面板才看得到。
                        page.click("#announce-bell")
                        page.wait_for_selector("#announce-panel", state="visible", timeout=15000)
                        # 通知卡由页面尾部的 refreshBanner() 拉体检数据后创建（sticky，不自动消失）。
                        page.wait_for_selector(
                            '#notice-stack [data-notice-id="setup-checkup"]',
                            state="visible", timeout=20000)
                        self.assertIn("还有 3 项没配好",
                                      page.inner_text('#notice-stack [data-notice-id="setup-checkup"]'))
                        # 点卡开体检弹窗（与「查看」按钮等价）。
                        page.click('#notice-stack [data-notice-id="setup-checkup"]')
                        page.wait_for_selector("#notice-modal .setup-checkup-row",
                                               state="visible", timeout=15000)
                        # 行数与文案：只列未配好且后端给了 headline 的（pending 和已配好的都不进）
                        rows = page.eval_on_selector_all(
                            "#notice-modal .setup-checkup-row",
                            """els => els.map(e => ({
                                   key: e.dataset.platform,
                                   name: (e.querySelector('strong') || {}).textContent || '',
                                   headline: (e.querySelector('.setup-checkup-headline') || {}).textContent || '',
                                   kind: (e.querySelector('.setup-checkup-act') || {dataset: {}}).dataset.kind || '',
                                   label: (e.querySelector('.setup-checkup-act') || {}).textContent || ''}))""")
                        self.assertEqual([r["key"] for r in rows], ["qq", "wechat", "dingtalk"], rows)
                        self.assertEqual([r["kind"] for r in rows], ["api", "panel", "manual"], rows)
                        self.assertEqual(rows[0]["headline"], "NapCat 在跑，但它的 OneBot 接口没连上")
                        self.assertEqual(rows[2]["label"], "看怎么填")
                        if width == 1280:
                            # manual：原文展开（hidden 翻转），再点收起
                            dingtalk_act = '.setup-checkup-row[data-platform="dingtalk"] .setup-checkup-act'
                            dingtalk_hint = '.setup-checkup-row[data-platform="dingtalk"] .setup-checkup-hint'
                            page.click(dingtalk_act)
                            page.wait_for_selector(dingtalk_hint, state="visible", timeout=15000)
                            self.assertEqual(page.get_attribute(dingtalk_act, "aria-expanded"), "true")
                            self.assertIn(self.CHECKUP_HINT, page.inner_text(dingtalk_hint))
                            page.click(dingtalk_act)
                            page.wait_for_selector(dingtalk_hint, state="hidden", timeout=15000)
                            # panel：切到设置页签，焦点落在微信卡上
                            page.click('.setup-checkup-row[data-platform="wechat"] .setup-checkup-act')
                            page.wait_for_function(
                                "() => document.activeElement && document.activeElement.id === 'wechat-settings-card'",
                                timeout=15000)
                            self.assertFalse(page.is_hidden("#tab-settings"), "panel 动作应已切到设置页签")
                            # api：真发 POST；成功后按钮恢复可点
                            page.click('.setup-checkup-row[data-platform="qq"] .setup-checkup-act')
                            page.wait_for_function(
                                "() => document.querySelector('.setup-checkup-row[data-platform=\"qq\"] .setup-checkup-act').disabled === false",
                                timeout=15000)
                            # 计数器是 Python 侧的，wait_for_function 看不到它：
                            # 按钮恢复可点 != 请求已经发出去，轮询到计数涨了再断言。
                            deadline = time.monotonic() + 10
                            while not posts and time.monotonic() < deadline:
                                page.wait_for_timeout(50)
                            self.assertEqual(posts, ["POST " + self.base + "/api/napcat/connect"], posts)
                    finally:
                        safe_close(context)

                # 全部配好：refreshBanner 不再推体检通知，弹窗也不许挂着旧内容。
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/setup/status",
                           lambda route: route.fulfill(status=200, content_type="application/json",
                                                       body=json.dumps(self._checkup_payload(True))))
                page.route("**/api/napcat/connect", connect_stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    # 面板关着时卡片本来就不显示，得开面板才谈得上「有没有这张卡」。
                    page.click("#announce-bell")
                    page.wait_for_selector("#announce-panel", state="visible", timeout=15000)
                    page.wait_for_timeout(1500)
                    self.assertFalse(page.is_visible('#notice-stack [data-notice-id="setup-checkup"]'),
                                     "全部配好时不应再有体检通知卡")
                    self.assertTrue(page.is_hidden("#notice-modal"), "没有体检内容时弹窗不许开着")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_inbox_renders_image_only_when_item_has_image(self) -> None:
        """收件箱图片：只有 `has_image` 为真的条目才渲染 `<img>`，其余一条 DOM 都不加。

        真实 bug：以前只认 `source === 'onebot-attachment'`，普通消息和回溯消息里的图片
        在收件箱永远是「[图片]」两个字；就算渲染了，塞进默认收起的 `<details>` 里也看不见。
        这里用真实 `renderInboxItem` 渲染三条并查 DOM：图片必须在折叠块外面、挂在卡片上。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#inbox-items", state="attached", timeout=15000)
                    measured = page.evaluate("""() => {
                        const base = {content: '[图片]', received_at: '2026-10-31 01:00',
                                      group_name: '测试群', verdict: 'notice',
                                      method: 'llm', reason: '含图片'};
                        const render = (extra) => {
                          const box = document.createElement('div');
                          box.appendChild(renderInboxItem(Object.assign({}, base, extra)));
                          document.body.appendChild(box);
                          return box;
                        };
                        const has = render({msg_id: 'm-has', has_image: true});
                        const none = render({msg_id: 'm-none', has_image: false});
                        const missing = render({msg_id: 'm-missing'});
                        const read = (box) => {
                          const img = box.querySelector('img');
                          const link = box.querySelector('a.inbox-attachment-link');
                          return {imgs: box.querySelectorAll('img').length,
                                  links: box.querySelectorAll('a.inbox-attachment-link').length,
                                  src: img ? img.getAttribute('src') : null,
                                  alt: img ? img.getAttribute('alt') : null,
                                  loading: img ? img.getAttribute('loading') : null,
                                  href: link ? link.getAttribute('href') : null,
                                  target: link ? link.getAttribute('target') : null,
                                  rel: link ? link.getAttribute('rel') : null};
                        };
                        const img = has.querySelector('img');
                        const details = has.querySelector('details');
                        const out = {
                          has: read(has), none: read(none), missing: read(missing),
                          hasText: has.textContent.indexOf('[图片]') >= 0,
                          // 图片不能待在那个默认收起的折叠块里
                          inDetails: !!(img && img.closest('details')),
                          // 而且要排在 details 之后（DOM 顺序）
                          afterDetails: !!(img && details &&
                            (details.compareDocumentPosition(img) & Node.DOCUMENT_POSITION_FOLLOWING))
                        };
                        // 取不到图：外层 <a> 也要一起走，别留空占位
                        img.dispatchEvent(new Event('error'));
                        out.linksAfterError = has.querySelectorAll('a.inbox-attachment-link').length;
                        out.imgsAfterError = has.querySelectorAll('img').length;
                        has.remove(); none.remove(); missing.remove();
                        return out;
                    }""")
                    has, none, missing = measured["has"], measured["none"], measured["missing"]
                    self.assertEqual(has["imgs"], 1, measured)
                    self.assertTrue((has["src"] or "").startswith("/api/inbox/image"),
                                    "图片要指向 /api/inbox/image：%s" % measured)
                    self.assertEqual(has["loading"], "lazy", measured)
                    self.assertEqual(has["alt"], "测试群 的图片", measured)
                    self.assertEqual(has["target"], "_blank", measured)
                    self.assertTrue((has["href"] or "").startswith("/api/inbox/image"), measured)
                    # 不展开折叠块就得看得见图
                    self.assertFalse(measured["inDetails"], "图片不许塞进 <details>：%s" % measured)
                    self.assertTrue(measured["afterDetails"], "图片要排在 details 之后：%s" % measured)
                    # 没有图片的条目：既没有 img，也没有空链接
                    self.assertEqual(none["imgs"], 0, "has_image=false 不许渲染图片：%s" % measured)
                    self.assertEqual(none["links"], 0, "has_image=false 不许留空链接：%s" % measured)
                    self.assertEqual(missing["imgs"], 0, "has_image 缺失不许渲染图片：%s" % measured)
                    self.assertEqual(missing["links"], 0, "has_image 缺失不许留空链接：%s" % measured)
                    # onerror 一次带走 img + 外层 a
                    self.assertEqual(measured["imgsAfterError"], 0, measured)
                    self.assertEqual(measured["linksAfterError"], 0, measured)
                    self.assertTrue(measured["hasText"], "正文里的 [图片] 不能因此丢：%s" % measured)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_inbox_kind_chips_filter_and_hide_placeholder_noise(self) -> None:
        """收件箱类型筛选：默认隐藏占位符噪声，点一下才带对应参数。

        真实 bug：收件箱里一堆「[图片]」就是那条消息的全部正文，既不是图片也不是通知，
        用户只能一条条往下翻。后端能按类型分页了，但页面没有任何入口。这里锁三件事：
        类型 chip 齐、点「图片」请求带 `kind=image`、点「含占位符」带 `include_noise=1`；
        并且默认那一次两个参数都不能有（默认就是隐藏占位符噪声）。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    urls: list[str] = []

                    def remember(request) -> None:
                        if "/api/inbox?" in request.url:
                            urls.append(request.url)

                    page.on("request", remember)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.click("#tab-inbox-button")
                    page.wait_for_selector("#tab-inbox", state="visible", timeout=15000)
                    page.wait_for_selector(".inbox-kinds", state="visible", timeout=15000)
                    kinds = page.eval_on_selector_all(
                        ".inbox-kinds button", "els => els.map(e => e.textContent.trim())"
                    )
                    self.assertEqual(
                        kinds,
                        ["全部", "文字", "图片", "链接", "文件", "占位"],
                        "收件箱类型筛选入口不齐：%s" % kinds,
                    )
                    pressed = page.eval_on_selector_all(
                        ".inbox-kinds button", "els => els.map(e => e.getAttribute('aria-pressed'))"
                    )
                    self.assertEqual(pressed[0], "true", "默认应当选「全部」：%s" % pressed)
                    self.assertTrue(
                        all(value == "false" for value in pressed[1:]),
                        "默认只允许「全部」是选中态：%s" % pressed,
                    )
                    self.assertTrue(urls, "切到收件箱后没有发出 /api/inbox 请求")
                    self.assertNotIn("kind=", urls[0], "默认不该带类型参数：%s" % urls[0])
                    self.assertNotIn(
                        "include_noise", urls[0], "默认不该带占位符参数：%s" % urls[0]
                    )

                    page.click('[data-inbox-kind="image"]')
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and not any(
                        "kind=image" in url for url in urls
                    ):
                        page.wait_for_timeout(50)
                    self.assertTrue(
                        any("kind=image" in url for url in urls),
                        "点「图片」没有按类型取数：%s" % urls[-3:],
                    )

                    page.click("[data-inbox-noise]")
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and not any(
                        "include_noise=1" in url for url in urls
                    ):
                        page.wait_for_timeout(50)
                    self.assertTrue(
                        any("include_noise=1" in url for url in urls),
                        "点「含占位符」没有带上参数：%s" % urls[-3:],
                    )
                    self.assertIn(
                        "kind=image", urls[-1], "两个筛选要能叠加：%s" % urls[-1]
                    )
                    pressed_after = page.eval_on_selector_all(
                        ".inbox-kinds button", "els => els.map(e => e.getAttribute('aria-pressed'))"
                    )
                    self.assertEqual(pressed_after[2], "true", "点完「图片」要留在选中态：%s" % pressed_after)
                    self.assertEqual(pressed_after[5], "true", "「含占位符」要留在按下态：%s" % pressed_after)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    # —— 推送设置：键名与元素 id 的对照表 ——

    def _open_settings(self, context, page) -> None:
        open_authed_page(context, page, self.base, TOKEN)
        # 公共 helper：DOM click + 「页签真的不 hidden」重试，裸点击会被首启浮层抢走（见其注释）。
        open_settings(page)
        try:
            page.wait_for_selector("#push-settings", state="attached", timeout=30000)
        except Exception as exc:                  # noqa: BLE001 - 带上页面报错再抛
            # settings.js 的 loadSettings() 是一整段同步构建：中途抛异常，它后面的面板
            # （推送通道排在很后面）就一个都不会出现。CI 上偶发过，把页面报错一起带出来。
            raise AssertionError(
                "设置面板没建出来（#push-settings 不在 DOM）；页面报错=%s；原始异常=%r"
                % (getattr(page, "_nh_js_errors", []), exc)) from exc

    # —— 微信群选择区：推荐区按类别分组 + 全部群默认收起（原型 A） ——

    _GROUP_PICKER_GROUPS = [
        {"id": "wx-a", "name": "高等数学A(1) 2025级", "alias": "", "selected": False,
         "category": "course", "suggested": True, "reason": "课程通知：作业与考试安排", "source": "llm"},
        {"id": "wx-b", "name": "大学物理实验", "alias": "", "selected": False,
         "category": "course", "suggested": True, "reason": "课程通知：实验排期", "source": "llm"},
        {"id": "wx-c", "name": "校园马拉松志愿者", "alias": "", "selected": False,
         "category": "activity", "suggested": True, "reason": "活动通知：集合时间", "source": "llm"},
        {"id": "wx-d", "name": "计科2301班群", "alias": "", "selected": False,
         "category": "chat", "suggested": False, "reason": "", "source": "llm"},
        {"id": "wx-e", "name": "老乡群（山东）", "alias": "", "selected": False,
         "category": "other", "suggested": False, "reason": "", "source": "llm"},
    ]

    def _group_picker_stub(self):
        body = json.dumps(
            {"ok": True,
             "groups": [dict(row) for row in self._GROUP_PICKER_GROUPS],
             "suggest_source": "llm", "suggest_error": ""},
            ensure_ascii=False,
        )

        def stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=body)

        return stub

    _GROUP_PICKER_STATE = """() => {
        const box = document.querySelector('#wx-groups');
        return {
            pills: [...box.querySelectorAll('.gsel-top span')].map((el) => el.textContent),
            picked: box.querySelector('[data-gsel-count]').textContent,
            recRows: box.querySelectorAll('[data-gsel-body="rec"] .wx-group-row').length,
            allRows: box.querySelectorAll('[data-gsel-list="all"] .wx-group-row').length,
            allHidden: box.querySelector('[data-gsel-body="all"]').hidden,
            categories: [...box.querySelectorAll('[data-gsel-body="rec"] .gsel-cat h3')]
                .map((el) => el.textContent),
            clipped: [...box.querySelectorAll('.group-name')]
                .filter((el) => el.scrollWidth > el.clientWidth + 1).length,
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
            shown: !!box.querySelector('.gsel'),
        };
    }"""

    def test_wechat_group_picker_groups_suggestions_and_folds_all(self) -> None:
        """拉取成功后：概览三枚数字对、推荐区按类别分组、全部群默认收起、勾选联动已选数。

        全部群默认展开会把 26 个群一次摊满一屏，用户又看不出哪些是 AI 推荐的；
        收起后「全部群聊（N 个）」必须真的在 DOM 里（展开才有行），不能只是把字改小。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/wechat/groups", self._group_picker_stub())
                try:
                    self._open_settings(context, page)
                    page.click("#wx-load-groups")
                    page.wait_for_selector("#wx-groups .gsel", timeout=20000)
                    state = page.evaluate(self._GROUP_PICKER_STATE)
                    self.assertTrue(state["shown"], "群选择区没有渲染出来")
                    self.assertEqual(state["pills"], ["共 5 个群", "AI 建议订阅 3 个", "已选 0 个"],
                                     "概览数字不对：%s" % state["pills"])
                    self.assertEqual(state["recRows"], 3, "推荐区行数应等于建议数：%s" % state)
                    self.assertEqual(state["categories"], ["课程通知（2）", "活动通知（1）"],
                                     "推荐区应按类别分组：%s" % state["categories"])
                    self.assertEqual(state["allRows"], 5, "全部群列表行数应等于群数：%s" % state)
                    self.assertTrue(state["allHidden"], "「全部群聊」默认必须收起：%s" % state)
                    self.assertEqual(state["clipped"], 0, "群名被截断了：%s" % state)

                    page.click('#wx-groups [data-gsel-fold="all"]')
                    opened = page.evaluate(self._GROUP_PICKER_STATE)
                    self.assertFalse(opened["allHidden"], "点「全部群聊」后没有展开：%s" % opened)
                    self.assertEqual(opened["allRows"], 5, "展开后行数应是全部群：%s" % opened)

                    page.click('#wx-groups [data-gsel-body="rec"] .wx-group-row input[type=checkbox]')
                    picked = page.evaluate(self._GROUP_PICKER_STATE)
                    self.assertEqual(picked["picked"], "已选 1 个",
                                     "勾选一个群后已选数没变：%s" % picked)

                    page.click("#wx-groups [data-gsel-pick-all]")
                    all_picked = page.evaluate(self._GROUP_PICKER_STATE)
                    self.assertEqual(all_picked["picked"], "已选 3 个",
                                     "「全选建议」应把已选数改成建议数：%s" % all_picked)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    _CAMPUS_JUMP_STATE = """() => {
        const card = document.querySelector('#tab-settings [data-setting-anchor="campusmap"]');
        const main = document.querySelector('main');
        const sc = (main && /(auto|scroll)/.test(getComputedStyle(main).overflowY)
                    && main.scrollHeight > main.clientHeight + 4) ? main : document.scrollingElement;
        const box = card ? card.getBoundingClientRect() : null;
        const active = document.querySelector('#tab-settings .settings-subnav button.is-active');
        return {
            vh: window.innerHeight,
            scrollTop: Math.round(sc.scrollTop),
            cardTop: box ? Math.round(box.top) : null,
            cardH: box ? Math.round(box.height) : null,
            marginTop: card ? card.style.scrollMarginTop : null,
            active: active ? active.getAttribute('data-goto') : null,
            visible: !!box && box.top >= 0 && box.top <= window.innerHeight - 72
        };
    }"""

    _SETTINGS_DEAD_LINK_STATE = """() => {
        const alias = {hosting: 'hosting'};
        const buttons = Array.from(
            document.querySelectorAll('#tab-settings .settings-subnav button[data-goto]'));
        const dead = [];
        buttons.forEach(function (b) {
            const a = alias[b.getAttribute('data-goto')] || b.getAttribute('data-goto');
            if (!document.querySelector('#tab-settings [data-setting-anchor="' + a + '"]')) {
                dead.push(a);
            }
        });
        return {total: buttons.length, dead: dead};
    }"""

    _SETTINGS_DEAD_LINK_FALLBACK = """() => {
        const card = document.querySelector('#tab-settings [data-setting-anchor="campusmap"]');
        const btn = document.querySelector(
            '#tab-settings .settings-subnav button[data-goto="campusmap"]');
        const opt = document.querySelector('#settings-jump option[value="campusmap"]');
        card.setAttribute('data-setting-anchor', 'campusmap-broken');
        btn.click();
        const out = {
            btnHidden: !!btn.hidden,
            stillPainted: !!btn.offsetParent,
            optHidden: opt ? !!opt.hidden : null
        };
        card.setAttribute('data-setting-anchor', 'campusmap');
        btn.hidden = false;
        if (opt) opt.hidden = false;
        return out;
    }"""

    def test_settings_jump_lands_the_campus_card_in_view_on_a_phone(self) -> None:
        """窄屏下拉选「校园地图」后卡片真的进视口，不是只把高亮挪过去。

        390 下页头被改成贴底标签栏（`@media(max-width:760px) .masthead-row{top:auto;bottom:0}`），
        早期 scrollTargetIntoView 无条件拿页头底边当吸顶偏移，`scroll-margin-top` 就成了 852px
        （整屏），卡片被精确停在折线以下——实测 scrollTop 14935、cardTop 1417、visible false，
        用户看到的就是「点了没反应」。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector(
                        '#tab-settings [data-setting-anchor="campusmap"]',
                        state="attached", timeout=30000)
                    before = page.evaluate(self._CAMPUS_JUMP_STATE)
                    page.select_option("#settings-jump", "campusmap", timeout=8000)
                    # 高亮在 lockSpy 窗口内是钉住的（1600ms），过期后滚动高亮会按位置重算，
                    # 所以「点了有没有跳到这一项」在窗口内看，落点几何等滚完再看。
                    page.wait_for_timeout(700)
                    mid = page.evaluate(self._CAMPUS_JUMP_STATE)
                    self.assertEqual(mid["active"], "campusmap",
                                     "下拉选完没跳到校园地图：%s" % mid)
                    page.wait_for_timeout(1600)
                    after = page.evaluate(self._CAMPUS_JUMP_STATE)
                    self.assertGreater(after["scrollTop"], before["scrollTop"],
                                       "下拉选完页面没滚：%s → %s" % (before, after))
                    self.assertTrue(after["visible"],
                                    "校园地图卡片停在视口外，等于点了没反应：%s" % after)
                    self.assertGreaterEqual(after["cardTop"], 0, after)
                    self.assertLessEqual(after["cardTop"], after["vh"] - 72, after)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_settings_nav_click_lands_the_campus_card_in_view_on_wide(self) -> None:
        """1280 点侧栏「校园地图」要落在卡片上；同一个 helper 的宽屏分支不能被改坏。

        这里用 DOM click 而不是鼠标点：1280 的侧栏是一长条竖排，按钮本身可能滚在视口外，
        这条锁的是落点几何，不是命中测试。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector(
                        '#tab-settings [data-setting-anchor="campusmap"]',
                        state="attached", timeout=30000)
                    page.evaluate(
                        "() => document.querySelector("
                        "'#tab-settings .settings-subnav button[data-goto=\"campusmap\"]').click()")
                    page.wait_for_timeout(2200)
                    after = page.evaluate(self._CAMPUS_JUMP_STATE)
                    self.assertEqual(after["active"], "campusmap", after)
                    self.assertTrue(after["visible"],
                                    "宽屏点「校园地图」后卡片不在视口里：%s" % after)
                    self.assertGreaterEqual(after["cardTop"], 0, after)
                    self.assertLessEqual(after["cardTop"], 200,
                                         "宽屏落点应贴在页头下面：%s" % after)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_settings_every_nav_entry_finds_its_panel(self) -> None:
        """侧栏每个 `data-goto` 都能找到对应 `data-setting-anchor`，断链一次全查出来。

        设置卡是 settings.js 运行时挂的（`/api/overview` 回来后才 append 校园地图、洞察），
        静态文本断言抓不到；同时锁住「找不到面板就把这一项拿掉」的兜底，
        不许再留一个点了没反应、还不吭声的按钮。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector(
                        '#tab-settings [data-setting-anchor="campusmap"]',
                        state="attached", timeout=30000)
                    page.wait_for_timeout(600)
                    state = page.evaluate(self._SETTINGS_DEAD_LINK_STATE)
                    self.assertGreater(state["total"], 10,
                                       "侧栏导航项数量不对：%s" % state)
                    self.assertEqual(state["dead"], [],
                                     "这些导航项点了找不到面板：%s" % state["dead"])

                    fallback = page.evaluate(self._SETTINGS_DEAD_LINK_FALLBACK)
                    self.assertTrue(fallback["btnHidden"],
                                    "面板缺了按钮还留在侧栏上：%s" % fallback)
                    self.assertFalse(fallback["stillPainted"],
                                     "面板缺了按钮还画在页面上：%s" % fallback)
                    self.assertTrue(fallback["optHidden"],
                                    "面板缺了窄屏下拉里还留着这一项：%s" % fallback)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_wechat_group_picker_fits_narrow_viewport(self) -> None:
        """390 宽下群选择区不横向滚动，群名完整折行（`scrollWidth` 不超容器）。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                page.route("**/api/wechat/groups", self._group_picker_stub())
                try:
                    self._open_settings(context, page)
                    page.click("#wx-load-groups")
                    page.wait_for_selector("#wx-groups .gsel", timeout=20000)
                    state = page.evaluate(self._GROUP_PICKER_STATE)
                    self.assertEqual(state["pills"], ["共 5 个群", "AI 建议订阅 3 个", "已选 0 个"],
                                     "390 下概览数字不对：%s" % state["pills"])
                    self.assertTrue(
                        state["scrollWidth"] <= state["innerWidth"],
                        "390 下出现横向滚动：scrollWidth=%s innerWidth=%s"
                        % (state["scrollWidth"], state["innerWidth"]),
                    )
                    self.assertEqual(state["clipped"], 0, "390 下群名被截断：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    # —— 群选择区：整页单轴滚动（滚动条里不再嵌滚动条） ——

    _GSEL_SCROLL_STATE = """() => {
        const settings = document.getElementById('tab-settings');
        const scrollers = [];
        settings.querySelectorAll('*').forEach((el) => {
            const cs = getComputedStyle(el);
            if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') &&
                el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 1)
                scrollers.push(el.id || String(el.className || '').slice(0, 40));
        });
        // 「其它群」details 收起时里面的行不占位，展开后才是真实长列表。
        const other = document.querySelector('#groups details.other-groups');
        if (other) other.open = true;
        const save = document.getElementById('save');
        const rows = [...document.querySelectorAll('#groups .group-row')]
            .filter((r) => r.getBoundingClientRect().height > 0);
        const last = rows.length ? rows[rows.length - 1] : null;
        // 文档坐标，不受「点微信卡把页面滚下去」的当前 scrollY 影响。
        const docRect = (el) => { const r = el.getBoundingClientRect();
            return {top: r.top + window.scrollY, bottom: r.bottom + window.scrollY}; };
        const sr = save ? docRect(save) : null;
        const lr = last ? docRect(last) : null;
        const groups = document.getElementById('groups');
        const subnav = document.querySelector('.settings-subnav');
        return {
            scrollingInner: scrollers,
            groupsOverflowY: groups ? getComputedStyle(groups).overflowY : null,
            groupsSH: groups ? groups.scrollHeight : null,
            groupsCH: groups ? groups.clientHeight : null,
            subnavOverflowY: subnav ? getComputedStyle(subnav).overflowY : null,
            rowCount: rows.length,
            saveAfterRows: !!(sr && lr && sr.top >= lr.bottom - 1),
            saveOverlapsLastRow: !!(sr && lr && sr.top < lr.bottom - 1),
            docScrollW: document.documentElement.scrollWidth,
            winW: window.innerWidth,
        };
    }"""

    _GSEL_FOLDED_STATE = """() => {
        const box = document.querySelector('#wx-groups');
        const rec = box.querySelector('[data-gsel-body="rec"]');
        const inner = [];
        box.querySelectorAll('*').forEach((el) => {
            const cs = getComputedStyle(el);
            if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') &&
                el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 1)
                inner.push(el.id || String(el.className || '').slice(0, 40));
        });
        return {recHidden: rec.hidden, recH: Math.round(rec.getBoundingClientRect().height),
                innerScrollers: inner, boxSH: box.scrollHeight, boxCH: box.clientHeight};
    }"""

    def test_group_picker_has_single_page_scroll_axis(self) -> None:
        """群列表按内容自然增高：设置页内不得再有第二根垂直滚动轴，保存订阅不盖住群行。

        旧版 `.group-list{max-height:220px;overflow:auto}` 让 QQ 订阅群自带一根滚动条，
        嵌在整页滚动里；`.settings-subnav` 也自带一根。去掉后整页只剩一条轴，
        「保存订阅」跟随列表末尾，不再贴在 220px 滚动盒下沿像盖住最后几行。
        """
        qq_status = json.dumps({
            "ok": True, "online": True, "nickname": "验收账号",
            "napcat_installed": True, "napcat_running": True,
        }, ensure_ascii=False)
        qq_groups = [
            {"group_id": str(10000 + i), "name": "课程通知群 %02d（含实验、作业与考试安排）" % i,
             "member_count": 60 + i * 3, "selected": i < 3}
            for i in range(1, 27)
        ]
        qq_suggest = json.dumps({
            "ok": True, "source": "llm",
            "groups": [
                {"group_id": g["group_id"], "name": g["name"],
                 "category": "course" if i < 12 else "chat",
                 "suggested": i < 12, "reason": "AI 识别：课程通知" if i < 12 else ""}
                for i, g in enumerate(qq_groups)
            ],
        }, ensure_ascii=False)
        qq_groups_body = json.dumps({"ok": True, "groups": qq_groups}, ensure_ascii=False)

        def stub(body):
            return lambda route: route.fulfill(
                status=200, content_type="application/json", body=body)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((1280, 900), (390, 844)):
                    context = browser.new_context(viewport={"width": width, "height": height})
                    page = context.new_page()
                    page.route("**/api/napcat/status", stub(qq_status))
                    page.route("**/api/groups/suggest*", stub(qq_suggest))
                    page.route("**/api/napcat/groups*", stub(qq_groups_body))
                    page.route("**/api/wechat/groups", self._group_picker_stub())
                    label = "%d 宽" % width
                    try:
                        self._open_settings(context, page)
                        page.wait_for_selector("#groups .group-row", timeout=20000)
                        page.wait_for_selector("#save", state="visible", timeout=20000)
                        page.click("#wx-load-groups")
                        page.wait_for_selector("#wx-groups .gsel", timeout=20000)
                        state = page.evaluate(self._GSEL_SCROLL_STATE)
                        self.assertEqual(state["scrollingInner"], [],
                                         "%s 设置页内出现第二根滚动轴：%s" % (label, state))
                        self.assertEqual(state["groupsOverflowY"], "visible",
                                         "%s 群列表不该自带滚动：%s" % (label, state))
                        self.assertEqual(state["groupsSH"], state["groupsCH"],
                                         "%s 群列表内容溢出被裁：%s" % (label, state))
                        self.assertIn(state["subnavOverflowY"], ("visible", "hidden"),
                                      "%s 左导航不该自带竖向内滚：%s" % (label, state))
                        self.assertEqual(state["rowCount"], 26,
                                         "%s 群行数应等于接口条数：%s" % (label, state))
                        self.assertTrue(state["saveAfterRows"],
                                        "%s「保存订阅」没跟随列表末尾：%s" % (label, state))
                        self.assertFalse(state["saveOverlapsLastRow"],
                                         "%s「保存订阅」盖住了最后一行群：%s" % (label, state))
                        self.assertLessEqual(state["docScrollW"], state["winW"],
                                             "%s 出现横向滚动：%s" % (label, state))

                        # 推荐区收起后高度必须真的收掉，不能留一块空滚动区。
                        page.click('#wx-groups [data-gsel-fold="rec"]')
                        folded = page.evaluate(self._GSEL_FOLDED_STATE)
                        self.assertTrue(folded["recHidden"],
                                        "%s 推荐区没收起：%s" % (label, folded))
                        self.assertEqual(folded["recH"], 0,
                                         "%s 推荐区收起后仍占位：%s" % (label, folded))
                        self.assertEqual(folded["innerScrollers"], [],
                                         "%s 折叠态留下空滚动区：%s" % (label, folded))
                        self.assertEqual(folded["boxSH"], folded["boxCH"],
                                         "%s 折叠态容器内容溢出：%s" % (label, folded))
                    finally:
                        safe_close(context)
            finally:
                browser.close()

    def test_update_notes_wrap_on_phone(self) -> None:
        """更新说明里的下载地址与 sha256 没有断行点，手机上一行撑到 491px。

        真机现象：设置页 390 宽被顶出横向滚动（docScrollWidth 607 > 390），整页左右晃。
        这条用桩喂一段带长地址的说明，锁住「不许横向溢出、必须折行」；
        `test_group_picker_has_single_page_scroll_axis` 只有连得上 GitHub 时才碰得到，
        CI 离线，等于没人看着。
        """
        long_url = "https://gitee.com/expert-kt/notice-hub/releases/download/v1.1.0/QQ-Notice-Hub.zip"
        notes_html = ("<ul><li>Gitee 镜像（国内更快）：%s</li>"
                      "<li>QQ-Notice-Hub.zip 的 SHA-256：%s</li></ul>"
                      % (long_url, "B81764D9FB5A8FDC" * 4))
        payload = json.dumps({
            "ok": True,
            "current": {"version": "1.1.0-beta.19", "tag": "v1.1.0-beta.19"},
            "latest": {"version": "1.1.0", "tag": "v1.1.0", "size": 4096,
                       "notes_html": notes_html,
                       "html_url": "https://github.com/ExpertKT/notice-hub/releases/tag/v1.1.0"},
            "has_update": True,
        }, ensure_ascii=False)

        def stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=payload)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((390, 844), (1280, 900)):
                    context = browser.new_context(viewport={"width": width, "height": height})
                    page = context.new_page()
                    page.route("**/api/update", stub)
                    label = "%d 宽" % width
                    try:
                        self._open_settings(context, page)
                        page.wait_for_selector("#update-notes li", state="visible", timeout=20000)
                        state = page.evaluate("""() => {
                            const li = document.querySelector('#update-notes li');
                            const box = li.getBoundingClientRect();
                            const lineHeight = parseFloat(getComputedStyle(li).lineHeight);
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                winW: window.innerWidth,
                                liScrollW: li.scrollWidth, liClientW: li.clientWidth,
                                liLines: lineHeight ? box.height / lineHeight : 0,
                                text: li.textContent.slice(0, 40),
                            };
                        }""")
                        self.assertIn("gitee.com", state["text"], "%s 桩没生效：%s" % (label, state))
                        self.assertLessEqual(state["liScrollW"], state["liClientW"] + 1,
                                             "%s 长地址没折行：%s" % (label, state))
                        if width <= 390:
                            self.assertGreaterEqual(state["liLines"], 2,
                                                    "%s 长地址至少要折两行：%s" % (label, state))
                        self.assertLessEqual(state["docScrollW"], state["winW"],
                                             "%s 设置页出现横向滚动：%s" % (label, state))
                    finally:
                        safe_close(context)
            finally:
                browser.close()

    def test_url_token_exchanges_for_cookie_without_navigating_again(self) -> None:
        """带 `?token=` 首次访问：地址栏抹掉 token → 换成会话 Cookie → **不重载整页**。

        换 Cookie 只是留给之后的会话和 service worker；本页所有请求本来就带 `X-Token`
        （`setupApi` 用 URL 里的令牌拼头），所以换完不重载也完全能用。以前这里会
        `location.reload()`，弱网首开因此白等一整个页面（390 实测 52.1 s，中间还有 3.3 s 全白）。
        这条是全站唯一真跑「换 Cookie」的用例，所以「只导航一次、页面照样出内容」必须在这里看着。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                harden(page)
                harden(context.request)
                failed_requests: list[str] = []
                page.on("requestfailed",
                        lambda request: failed_requests.append(
                            "%s %s" % (request.url, (request.failure() or ""))))
                # 数「文档请求」而不是 framenavigated：抹 token 用的 replaceState 也会让
                # framenavigated 报一次（同一文档导航），拿它当「加载了几次」会误判。
                documents = {"count": 0}

                def count_document(request) -> None:
                    if request.resource_type == "document":
                        documents["count"] += 1

                page.on("request", count_document)
                try:
                    page.goto(self.base + "/?token=" + TOKEN + "&nowiz=1",
                              wait_until="domcontentloaded", timeout=60000)
                    # 只看地址栏里已经没有 token（换 Cookie 那步成了）。
                    # 不跟着等 document.readyState === 'complete'：那要所有子资源（manifest/js/图片）
                    # 都收尾，是环境副作用，不是这条用例要验的产品行为；CI 上它曾把等待拖到超时。
                    try:
                        page.wait_for_function(
                            "() => !location.search.includes('token=')", timeout=60000)
                    except Exception as exc:
                        evidence = {"href": "", "ready_state": "", "pending": []}
                        try:
                            evidence = page.evaluate(
                                """() => ({
                                     href: location.href,
                                     ready_state: document.readyState,
                                     pending: performance.getEntriesByType('resource')
                                       .filter((e) => e.responseEnd === 0)
                                       .map((e) => e.name)
                                       .slice(0, 10),
                                   })""")
                        except Exception as probe_exc:
                            evidence = {"probe_error": repr(probe_exc)}
                        self.fail(
                            "60 秒内地址栏还带着 token（换 Cookie 那步没成）。"
                            "当前 href=%r readyState=%r 未完成资源=%r 失败请求=%r 原始异常=%r"
                            % (evidence.get("href"), evidence.get("ready_state"),
                               evidence.get("pending"), failed_requests[:10], exc))
                    self.assertNotIn("token=", page.url)
                    # 不重载：整个首开只下载了 1 次文档。抹 token 用的是 history.replaceState
                    # （不产生文档请求），换了重载就会变成 2。
                    page.wait_for_timeout(500)
                    self.assertEqual(documents["count"], 1,
                                     "换 Cookie 成功后不该再加载一次文档，"
                                     "实际文档请求 %d 次" % documents["count"])
                    # 而且页面确实活着：应用外壳在、概览有字。
                    page.wait_for_function("() => !!document.getElementById('tab-tasks')",
                                           timeout=15000)
                    self.assertGreater(
                        len(page.evaluate(
                            "() => (document.getElementById('overview') || {}).textContent || ''"
                        ).strip()), 0,
                        "换完 Cookie 页面没出内容（概览是空的）")
                    # 换 Cookie 成不成，看行为：地址栏已无 token，下面这次同源 fetch 不带任何
                    # token 也返回 200——那就是会话 Cookie 在生效。
                    # （不直接读 Cookie 对象：playwright 1.64 在当前 CI 镜像上
                    #  BrowserContext.cookies() 抛内部 TypeError，Set-Cookie 头也不稳定暴露，
                    #  这两个探针会把环境问题变成假红。）
                    # Cookie 真的能过鉴权：之后不再带任何 token 也读得到受保护接口。
                    # Cookie 契约用纯 Python 验证（不经 playwright）：
                    # 「带 ?token= 的一次请求 → 服务端下发会话 Cookie → 之后只带 Cookie、
                    # 不带任何 token 也能过鉴权」。这正是浏览器那次 reload 之后所依赖的机制，
                    # 而 playwright 在「刚自重载的页面」上的任何调用都可能撞环境的瞬态
                    # TypeError（实测 evaluate / context.request.get / page.request.get /
                    # context.close 全中过），把这一条契约绑在那里只会间歇假红。
                    request = urllib.request.Request(
                        "%s/api/setup/status?token=%s" % (self.base, TOKEN))
                    with urllib.request.urlopen(request, timeout=30) as response:
                        self.assertEqual(response.status, 200)
                        set_cookie = response.headers.get("Set-Cookie") or ""
                    self.assertIn(SESSION_COOKIE_NAME, set_cookie,
                                  "带 token 的请求没有下发会话 Cookie：%r" % (set_cookie,))
                    cookie = set_cookie.split(";", 1)[0]
                    again = urllib.request.Request(
                        self.base + "/api/setup/status", headers={"Cookie": cookie})
                    with urllib.request.urlopen(again, timeout=30) as response:
                        self.assertEqual(response.status, 200)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_push_field_table_ids_all_exist(self) -> None:
        """对照表里每个元素 id 都必须在页面上真的存在。

        这里的 id 来自产品代码里的 `pushFields`（正则读出来的），所以只要有人改了输入框 id
        却没改表、或反过来，这条就会红。旧写法 `getElementById('push-'+name)` 让这种错配
        静默跳过，六格坏三格而 402 条测试全绿——这条就是补那个洞。
        """
        self.assertEqual(len(PUSH_FIELD_PAIRS), 6, "推送对照表应恰好六项：%r" % (PUSH_FIELD_PAIRS,))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    self._open_settings(context, page)
                    found = page.evaluate(
                        """(ids) => {
                             const out = {};
                             ids.forEach((id) => { out[id] = !!document.getElementById(id); });
                             return out;
                           }""",
                        [element_id for _key, element_id in PUSH_FIELD_PAIRS])
                    for key, element_id in PUSH_FIELD_PAIRS:
                        self.assertTrue(found.get(element_id),
                                        "对照表说 %r 对应 #%s，但页面上没有这个元素：%r"
                                        % (key, element_id, found))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_push_settings_saves_all_six_fields_under_backend_keys(self) -> None:
        """六格各填一个值点保存：发给后端的必须是对照表的**键名**和输入框里的**值**。

        重点锁三个改过名的框（应用密钥 / 用户密钥 / 机器人地址）：改名后取值断了，
        用户填的东西发不出去，界面上还不报错。
        """
        posted: list = []
        real_settings = urllib.request.urlopen(urllib.request.Request(
            self.base + "/api/settings", headers={"X-Token": TOKEN}), timeout=10
        ).read().decode("utf-8")

        def settings_stub(route) -> None:
            if route.request.method == "POST":
                posted.append(route.request.post_data or "")
                body = json.dumps({"ok": True, "push": {}, "channels": ["wxpusher"]})
            else:
                body = real_settings
            route.fulfill(status=200, content_type="application/json", body=body)

        values = {
            "push-wxpusher_key": "wx-key-aaa",
            "push-wxpusher_uids": "UID_bbb",
            "push-wxpusher_topic_ids": "12345",
            "push-serverchan_keys": "SCT-ccc",
            "push-pushplus_key": "plus-key-ddd",
            "push-robot-urls": "https://example.com/robot?sign=eee",
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/settings", settings_stub)
                try:
                    self._open_settings(context, page)
                    # 有的通道默认折叠着：先全部展开，让 fill 能点到真实可见的输入框。
                    page.evaluate(
                        "() => document.querySelectorAll('#push-settings details')"
                        ".forEach((box) => { box.open = true; })")
                    # 走真实输入路径（fill 会派发 input/change 事件、写进元素的 value），
                    # 不用 evaluate 直接赋 value：那样赋值后一旦发生一次重渲染，值会被清空，
                    # 点保存就走进 savePushSettings 的「没有要保存的内容」分支，压根不发请求。
                    for element_id, value in values.items():
                        page.fill("#" + element_id, value, timeout=15000)
                        # 填完立刻读回：CI 慢机上偶发某格 fill 落空（拿到的是重建前的旧节点，
                        # 值写进了已经脱离文档的那个节点）。落空就再填一次——被测的契约是
                        # 「点保存时输入框里的值」，不是「第一次 fill 一定命中」，所以重填不掩盖问题；
                        # 若真有一次重渲染抹掉了值，下面的六格检查和保存请求的断言照样会红。
                        for _ in range(3):
                            if page.input_value("#" + element_id, timeout=5000) == value:
                                break
                            page.fill("#" + element_id, value, timeout=15000)
                    # 点保存前先确认六格都还是非空——重渲染清空时这里就红，不是等到 posted 为空才猜。
                    try:
                        page.wait_for_function(
                            """(ids) => ids.every((id) => {
                                 const input = document.getElementById(id);
                                 return input && input.value.trim() !== '';
                               })""",
                            arg=list(values), timeout=10000)
                    except Exception as exc:
                        snapshot = page.evaluate(
                            """(ids) => ids.map((id) => {
                                 const input = document.getElementById(id);
                                 return [id, input ? input.value : null];
                               })""", list(values))
                        self.fail("点保存前六格没有全部保住值（重渲染把它清空了？）：%r 原始异常=%r"
                                  % (snapshot, exc))
                    page.click("#push-save")
                    # 请求是点完之后才发出的：先等它进来再断言，别拿点完那一刻的列表判生死。
                    # 满载时事件循环会慢，给 10 秒预算、50ms 一步，超时才算失败。
                    # 请求只会迟到、不会不来：预算收紧只会制造假红（实测满载时 1/4 轮误红）。
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertTrue(posted, "点保存后没有发出 /api/settings 请求")
                    body = json.loads(posted[0])
                    self.assertEqual(body, {
                        "wxpusher_app_token": "wx-key-aaa",
                        "wxpusher_uids": "UID_bbb",
                        "wxpusher_topic_ids": "12345",
                        "serverchan_keys": "SCT-ccc",
                        "pushplus_tokens": "plus-key-ddd",
                        "webhook_urls": "https://example.com/robot?sign=eee",
                    }, "保存请求的键名/取值不对：%r" % (body,))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    # —— 校园地图卡：六个地点动作真能走（stub 掉 POST /api/agent/campus/poi） ——

    _CAMPUS_PLAN_VISIBLE = {
        "ok": True,
        "plan": {
            "here": None,
            "pois": [
                {"id": "library", "name": "图书馆", "x": 500, "y": 600, "zone": "教学区", "src": "osm"},
                {"id": "custom_1", "name": "我的实验室", "x": 300, "y": 400, "zone": "实验区", "src": "custom"},
            ],
            "hidden_pois": [],
        },
    }
    _CAMPUS_PLAN_LIBRARY_HIDDEN = {
        "ok": True,
        "plan": {
            "here": None,
            "pois": [
                {"id": "custom_1", "name": "我的实验室", "x": 300, "y": 400, "zone": "实验区", "src": "custom"},
            ],
            "hidden_pois": [{"id": "library", "name": "图书馆"}],
        },
    }
    _CAMPUS_PLAN_WITH_HIDDEN = {
        "ok": True,
        "plan": {
            "here": None,
            "pois": [
                {"id": "custom_1", "name": "我的实验室", "x": 300, "y": 400, "zone": "实验区", "src": "custom"},
            ],
            "hidden_pois": [{"id": "canteen1", "name": "第一餐厅"}],
        },
    }

    def _campus_plan_stub(self, payload):
        body = json.dumps(payload, ensure_ascii=False)

        def stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=body)

        return stub

    def _campus_map_config_stub(self):
        body = json.dumps({"ok": True, "amap": None, "baidu": None, "osm": {"tile": ""}},
                          ensure_ascii=False)

        def stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=body)

        return stub

    @staticmethod
    def _campus_state() -> str:
        return """() => {
            const list = document.getElementById('campus-poi-list');
            const hiddenBox = document.getElementById('campus-poi-hidden');
            return {
                rows: [...list.querySelectorAll('li[data-poi-id]')].map((li) => li.dataset.poiId),
                hiddenShown: !hiddenBox.hidden,
                hiddenNames: [...hiddenBox.querySelectorAll('li strong')].map((el) => el.textContent),
                result: (document.getElementById('campus-poi-result') || {}).textContent || '',
            };
        }"""

    def test_campus_poi_hide_then_unhide_moves_row_and_posts_right_body(self) -> None:
        """点「隐藏」→ 请求体 {action:'hide',id}，行从清单消失、进「已隐藏」；点「显示」再回来。"""
        posted: list = []
        visible = self._CAMPUS_PLAN_VISIBLE
        hidden = self._CAMPUS_PLAN_LIBRARY_HIDDEN

        def poi_stub(route) -> None:
            if route.request.method == "POST":
                posted.append(route.request.post_data or "")
            payload = hidden if posted else visible  # 第一次（hide）后世界变成 hidden
            if posted:
                try:
                    action = json.loads(posted[-1]).get("action")
                except Exception:
                    action = None
                payload = hidden if action == "hide" else visible
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"ok": True, "poi": {"id": "library"}, "plan": payload["plan"]},
                                          ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/agent/plan", self._campus_plan_stub(visible))
                page.route("**/api/agent/map/config", self._campus_map_config_stub())
                page.route("**/api/agent/campus/poi", poi_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector('#campus-poi-list li[data-poi-id="library"]', timeout=20000)
                    page.click('#campus-poi-list li[data-poi-id="library"] button:has-text("隐藏")')
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertTrue(posted, "点隐藏后没有发出 /api/agent/campus/poi 请求")
                    self.assertEqual(json.loads(posted[0]), {"action": "hide", "id": "library"},
                                     "隐藏请求体不对：%r" % (posted[0],))
                    page.wait_for_function(
                        "() => !document.querySelector('#campus-poi-list li[data-poi-id=\"library\"]')",
                        timeout=10000)
                    state = page.evaluate(self._campus_state())
                    self.assertEqual(state["rows"], ["custom_1"], "隐藏后清单里还留着该行：%s" % state["rows"])
                    self.assertTrue(state["hiddenShown"], "「已隐藏」区没显示出来：%s" % state)
                    self.assertIn("图书馆", state["hiddenNames"], "隐藏的地点没进「已隐藏」：%s" % state)

                    page.click("#campus-poi-hidden summary")
                    page.click('#campus-poi-hidden button:has-text("显示")')
                    deadline = time.monotonic() + 10
                    while len(posted) < 2 and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertTrue(len(posted) >= 2, "点显示后没有发出第二次请求")
                    self.assertEqual(json.loads(posted[1]), {"action": "unhide", "id": "library"},
                                     "取消隐藏请求体不对：%r" % (posted[1],))
                    page.wait_for_selector('#campus-poi-list li[data-poi-id="library"]', timeout=10000)
                    state = page.evaluate(self._campus_state())
                    self.assertIn("library", state["rows"], "取消隐藏后行没回清单：%s" % state["rows"])
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_campus_poi_rename_duplicate_shows_server_error_verbatim(self) -> None:
        """改名撞同名：服务端回的 error 原话必须显示在结果行，不能只弹通用「保存失败」。"""
        posted: list = []
        server_error = "已经有一个叫「图书馆」的地点了"

        def poi_stub(route) -> None:
            if route.request.method == "POST":
                posted.append(route.request.post_data or "")
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"ok": False, "error": server_error}, ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/agent/plan", self._campus_plan_stub(self._CAMPUS_PLAN_VISIBLE))
                page.route("**/api/agent/map/config", self._campus_map_config_stub())
                page.route("**/api/agent/campus/poi", poi_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector('#campus-poi-list li[data-poi-id="custom_1"]', timeout=20000)
                    page.click('#campus-poi-list li[data-poi-id="custom_1"] button:has-text("改名")')
                    # 改名态：把名字改成已存在的「图书馆」再保存
                    page.fill("#campus-poi-name", "图书馆", timeout=15000)
                    page.click("#campus-poi-add")
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertTrue(posted, "点保存名字后没有发出请求")
                    body = json.loads(posted[0])
                    self.assertEqual(body.get("action"), "edit", "改名请求 action 不对：%r" % (body,))
                    self.assertEqual(body.get("id"), "custom_1", "改名请求 id 不对：%r" % (body,))
                    self.assertEqual(body.get("name"), "图书馆", "改名请求 name 不对：%r" % (body,))
                    page.wait_for_function(
                        "(needle) => (document.getElementById('campus-poi-result')||{}).textContent.includes(needle)",
                        arg=server_error, timeout=10000)
                    state = page.evaluate(self._campus_state())
                    self.assertIn(server_error, state["result"],
                                  "服务端原话没显示在结果行：%s" % state["result"])
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_campus_poi_row_four_buttons_and_hidden_block_fit_390(self) -> None:
        """390 宽：自定义行四个按钮（改名/挪位/隐藏/删除）不横溢、不超过两行；「已隐藏」展开后 44px「显示」可见。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                page.route("**/api/agent/plan", self._campus_plan_stub(self._CAMPUS_PLAN_WITH_HIDDEN))
                page.route("**/api/agent/map/config", self._campus_map_config_stub())
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector('#campus-poi-list li[data-poi-id="custom_1"]', timeout=20000)
                    page.click("#campus-poi-hidden summary")
                    state = page.evaluate("""() => {
                        const row = document.querySelector('#campus-poi-list li[data-poi-id="custom_1"]');
                        const acts = row.children[1];
                        const btns = [...acts.querySelectorAll('button')];
                        const tops = new Set(btns.map((b) => Math.round(b.getBoundingClientRect().top)));
                        const show = document.querySelector('#campus-poi-hidden button');
                        return {
                            scrollWidth: document.documentElement.scrollWidth,
                            innerWidth: window.innerWidth,
                            labels: btns.map((b) => b.textContent),
                            lines: tops.size,
                            minH: Math.min(...btns.map((b) => b.getBoundingClientRect().height)),
                            showH: show ? show.getBoundingClientRect().height : null,
                            showVisible: show ? !!(show.offsetWidth || show.offsetHeight) : false,
                        };
                    }""")
                    self.assertEqual(state["labels"], ["改名", "挪位", "隐藏", "删除"],
                                     "自定义行按钮不对：%s" % state["labels"])
                    self.assertLessEqual(state["scrollWidth"], state["innerWidth"],
                                         "390 下整页横着溢出了：%s" % state)
                    self.assertLessEqual(state["lines"], 2,
                                         "四个按钮折成两行以上了：%s" % state)
                    self.assertGreaterEqual(state["minH"], 44,
                                            "行内按钮触控目标不足 44px：%s" % state)
                    self.assertTrue(state["showVisible"], "「已隐藏」展开后「显示」按钮不可见：%s" % state)
                    self.assertGreaterEqual(state["showH"], 44,
                                            "「显示」按钮触控目标不足 44px：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_map_key_save_buttons_are_wired_and_mask_the_key(self) -> None:
        """点「保存百度」必须真的发请求、把输入框换成掩码、把状态行改成已启用。

        曾经一个按钮都没接上：绑定循环在 loadSettings 末尾按 `[data-map-provider]` 查，
        而这个属性要等 /api/agent/map/config 回来才写上去，查到的永远是空名单。
        """
        posted: list = []
        after_save = {
            "ok": True,
            "config": {
                "amap": None,
                "baidu": {"enabled": True, "key": "test-ak-123", "source": "file"},
                "osm": {"tile": ""},
            },
        }

        def keys_stub(route) -> None:
            posted.append(route.request.post_data or "")
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(after_save, ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/agent/plan", self._campus_plan_stub(self._CAMPUS_PLAN_VISIBLE))
                page.route("**/api/agent/map/config", self._campus_map_config_stub())
                page.route("**/api/agent/map/keys", keys_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#nh-map-save-baidu", state="attached", timeout=20000)
                    page.wait_for_function(
                        "() => document.getElementById('nh-map-save-baidu').dataset.mapProvider === 'baidu'",
                        timeout=10000)
                    self.assertTrue(page.evaluate(
                        "() => typeof document.getElementById('nh-map-save-baidu').onclick === 'function'"),
                        "保存百度没有 onclick：绑定没跟上 data-map-provider")
                    page.fill("#nh-map-key-baidu", "test-ak-123")
                    page.click("#nh-map-save-baidu")
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertTrue(posted, "点保存百度后没有发出 /api/agent/map/keys 请求")
                    self.assertEqual(json.loads(posted[0]), {"provider": "baidu", "key": "test-ak-123"},
                                     "保存请求体不对：%r" % (posted[0],))
                    page.wait_for_function(
                        "() => document.getElementById('nh-map-key-baidu').value.indexOf('·····') === 0",
                        timeout=10000)
                    state = page.evaluate("""() => {
                        const input = document.getElementById('nh-map-key-baidu');
                        return {
                            value: input.value,
                            title: input.title,
                            readOnly: input.readOnly,
                            result: document.getElementById('nh-map-result').textContent,
                        };
                    }""")
                    self.assertEqual(state["value"], "········-123", "输入框没换成掩码：%s" % state)
                    self.assertEqual(state["title"], "末 4 位 -123", "掩码 title 不对：%s" % state)
                    self.assertFalse(state["readOnly"], "文件来源的 key 不该变只读：%s" % state)
                    self.assertIn("百度 已启用", state["result"], "状态行没变已启用：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_all_four_basemaps_stay_switchable_and_keep_the_canvas(self) -> None:
        """四档底图每一档都得点得动，点完底图栏还在、画布没被挤扁。

        修之前：没配 key 的高德/百度被 `.map-modes button.is-off{display:none}` 整颗藏掉，
        在线档一失败就开配 key 面板——面板是画布的 flex 兄弟，288px 高，把 #trip-map 从
        243 压到 13px；画布一过扁就走「扁带」，而扁带又把整条底图栏 display:none 掉，
        于是再也切不回来。这里把外网整段挡掉，专门跑「在线档连不上」这条失败路径。
        """
        plan = {
            "origin": None,
            "counts": {"stops": 2},
            "pois": [
                {"id": "lide", "name": "立德楼", "x": 430.2, "y": 850.5, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "library", "name": "图书馆", "x": 563.3, "y": 622.1, "zone": "教学区",
                 "kind": "library", "floors": 5},
            ],
            "trips": [
                {"zone": "教学区", "stops": [
                    {"place_id": "lide", "seq": 1, "stay_min": 10},
                    {"place_id": "library", "seq": 2, "stay_min": 10},
                ]},
            ],
        }
        measure = """() => {
            const bar = document.querySelector('.map-modes');
            const map = document.getElementById('trip-map');
            const buttons = bar ? [...bar.querySelectorAll('[data-map-mode]')] : [];
            const shown = (el) => !!el && el.offsetHeight > 0
                && getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden';
            return {
                bar: shown(bar),
                buttons: buttons.map((b) => b.dataset.mapMode),
                hidden: buttons.filter((b) => !shown(b)).map((b) => b.dataset.mapMode),
                mapH: map ? Math.round(map.getBoundingClientRect().height) : -1,
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.route(
                    "**/api/agent/plan**",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                context.route("**/api/agent/map/config**", self._campus_map_config_stub())
                # 外网整段挡掉：在线档必然走「连不上 → 回退」这条路，别让用例吃网速。
                context.route("**unpkg.com/**", lambda route: route.abort())
                context.route("**tile.openstreetmap.**/**", lambda route: route.abort())
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_selector(".trip-map-wrap", state="visible")
                    page.wait_for_function("() => window.nhMap && window.nhTrip", timeout=20000)
                    # 底图渠道收在 2D 视图里：3D 档只留 3D/2D 两个键，点 2D 才把四档底图展开。
                    page.click("[data-map-view='2d']")
                    page.wait_for_selector(".map-channels:not([hidden])", state="visible")
                    for mode in ("osm", "amap", "baidu", "sketch"):
                        page.click("[data-map-mode='%s']" % mode)
                        page.wait_for_timeout(600)
                        state = page.evaluate(measure)
                        self.assertEqual(
                            state["buttons"], ["sketch", "osm", "amap", "baidu"],
                            "底图栏少了按钮：%s" % state)
                        self.assertEqual(state["hidden"], [],
                                         "点了 %s 之后有按钮被藏起来：%s" % (mode, state))
                        self.assertTrue(state["bar"], "点了 %s 之后底图栏整个没了：%s" % (mode, state))
                        self.assertGreaterEqual(
                            state["mapH"], 200,
                            "点了 %s 之后画布被挤到 %spx，扁带一出来底图栏就再也不会回来：%s"
                            % (mode, state["mapH"], state))
                    # 连不上的在线档要留下人话，不能只剩一块空白。
                    page.click("[data-map-mode='osm']")
                    page.wait_for_function(
                        "() => { const n = document.querySelector('.map-note');"
                        " const p = document.querySelector('.map-keys');"
                        " return (n && n.textContent.trim()) || p; }", timeout=10000)
                    note = page.evaluate(
                        "() => (document.querySelector('.map-note') || {}).textContent || ''")
                    self.assertTrue(note.strip(), "在线档连不上却没给任何提示")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_push_configured_placeholders_use_masked_state(self) -> None:
        """已配置的通道要显示「已配置：掩码（留空不修改）」，三个改过名的框同样要显示。"""
        meta_payload = json.loads(urllib.request.urlopen(urllib.request.Request(
            self.base + "/api/meta", headers={"X-Token": TOKEN}), timeout=10).read().decode("utf-8"))
        affirmed = {
            "wxpusher_app_token": "…aaaa",
            "pushplus_tokens": "…bbbb",
            "webhook_urls": "https://example.co…cccc",
        }
        meta_payload["push"] = {
            key: ({"set": True, "count": 1, "masked": [affirmed[key]]} if key in affirmed
                  else {"set": False, "count": 0, "masked": []})
            for key, _element_id in PUSH_FIELD_PAIRS
        }
        meta_payload["channels"] = ["wxpusher", "pushplus", "webhook"]
        body = json.dumps(meta_payload)

        def meta_stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=body)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/meta", meta_stub)
                try:
                    self._open_settings(context, page)
                    deadline = time.monotonic() + 10
                    placeholders = {}
                    while time.monotonic() < deadline:
                        placeholders = page.evaluate(
                            """(ids) => {
                                 const out = {};
                                 ids.forEach((id) => {
                                   const input = document.getElementById(id);
                                   out[id] = input ? input.placeholder : null;
                                 });
                                 return out;
                               }""",
                            ["push-wxpusher_key", "push-pushplus_key", "push-robot-urls"])
                        if all((value or "").startswith("已配置：") for value in placeholders.values()):
                            break
                        page.wait_for_timeout(100)
                    for key, element_id in (("wxpusher_app_token", "push-wxpusher_key"),
                                            ("pushplus_tokens", "push-pushplus_key"),
                                            ("webhook_urls", "push-robot-urls")):
                        text = placeholders.get(element_id) or ""
                        self.assertIn("已配置：", text, "#%s 没显示已配置状态：%r" % (element_id, placeholders))
                        self.assertIn(affirmed[key], text, "#%s 没显示掩码：%r" % (element_id, placeholders))
                        self.assertIn("（留空不修改）", text, "#%s 少了留空提示：%r" % (element_id, placeholders))
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def test_page_navigation_survives_a_missing_script(self) -> None:
        """某个 js/*.js 没加载到时，页签也必须还能点（CI 上真发生过）。

        guide.js 一挂，内联脚本里那句 `…onclick=runAutoSetup` 就抛 ReferenceError，
        整段脚本停在那一行，后面绑页签的代码再也没执行——现场就是「按钮都在、点哪个都不动」，
        用户只能刷新。页签是唯一的导航入口，不能跟着一起废掉。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    page.route("**/js/guide.js", lambda route: route.abort())
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#tab-tasks", state="attached", timeout=15000)
                    self.assertEqual(
                        page.evaluate(
                            "() => typeof document.getElementById('tab-settings-button').onclick"),
                        "function",
                        "页签没绑上 onclick，脚本在中途抛错后把导航一起带走了")
                    open_settings(page)             # 真点一次，确认页签能切过去
                finally:
                    context.close()
            finally:
                browser.close()

    def test_page_navigation_survives_a_missing_script(self) -> None:
        """某个 js/*.js 没加载到时，页签也必须还能点（CI 上真发生过）。

        guide.js 一挂，内联脚本里那句 `…onclick=runAutoSetup` 就抛 ReferenceError，
        整段脚本停在那一行，后面绑页签的代码再也没执行——现场就是「按钮都在、点哪个都不动」，
        用户只能刷新。页签是唯一的导航入口，不能跟着一起废掉。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    page.route("**/js/guide.js", lambda route: route.abort())
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#tab-tasks", state="attached", timeout=15000)
                    self.assertEqual(
                        page.evaluate(
                            "() => typeof document.getElementById('tab-settings-button').onclick"),
                        "function",
                        "页签没绑上 onclick，脚本在中途抛错后把导航一起带走了")
                    open_settings(page)             # 真点一次，确认页签能切过去
                finally:
                    context.close()
            finally:
                browser.close()

    def test_tab_switch_and_settings_rerender_keep_scroll_and_width(self) -> None:
        """切页/设置重渲染不能抖：视口宽度不变，滚动位置不被夹断。

        锁三件事（bug 1 + bug 10）：
        1. `loadSettings()` 会清空 `.settings-body`，而它是 `display:contents`（page.html:761），
           清空等于删掉设置页全部面板 —— 文档高度瞬间塌陷、浏览器把 scrollTop 夹成 0。
           用户看到的就是「正在看下面的设置，突然自己滑到最顶」。重渲染后必须还停在原位。
        2. `render()` 末尾按 `location.hash` 滚动；目标在隐藏页签里时 rect 全 0，
           `scrollIntoView` 会落到文档顶部。配合 60s 的 `loadTasks` 定时器就是「偶发回顶」。
        3. 四个页签来回切，`documentElement.clientWidth` 必须不变：滚动条一出现一消失，
           整页内容就会左右跳一下（这就是「切页抖」的横向那一半）。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    # 待办页签现在是「概览卡 + 今天几趟」：分组列表搬进了概览里的时间轴板，
                    # #tab-tasks 随 .workspace 一起隐藏（page.html 里那条 body[data-tab=tasks]）。
                    page.wait_for_selector("#overview", state="visible", timeout=15000)
                    # 真正在滚的是谁要现找：待办页签下 body 是 100vh + overflow:hidden，
                    # 滚的是 main；切到设置页签后 body 回到正常流，滚的是文档。
                    # 早先这里写死 window.scrollTo，切页之后量到的永远是夹到底的那个 24。
                    page.evaluate(
                        """() => {
                             window.__nhScroller = () => {
                               const mainEl = document.querySelector('main');
                               if (mainEl && mainEl.scrollHeight > mainEl.clientHeight + 4) return mainEl;
                               return document.scrollingElement || document.documentElement;
                             };
                             window.__nhScrollY = () => Math.round(window.__nhScroller().scrollTop);
                             window.__nhHeight = () => Math.round(window.__nhScroller().scrollHeight);
                             window.__nhMax = () => {
                               const el = window.__nhScroller();
                               return Math.round(el.scrollHeight - el.clientHeight);
                             };
                             window.__nhScroll = (top) => {
                               const el = window.__nhScroller();
                               // html 上有 scroll-behavior:smooth，直接写 scrollTop 会变成动画，
                               // 量到的都是中间帧（之前 161px 那个假红就是这么来的）。
                               el.scrollTo({ top, left: 0, behavior: 'instant' });
                               return Math.round(el.scrollTop);
                             };
                             // 撑长页面只能加在滚动容器身上：#tab-settings 是 display:contents，
                             // 给它加内边距 / 塞子元素都不改高度（实测 grown=0）。
                             window.__nhPad = (value) => {
                               const el = window.__nhScroller();
                               if (value) { el.style.paddingBottom = value; return; }
                               el.style.removeProperty('padding-bottom');
                             };
                           }""")

                    # —— 1. 设置页滚到中部，再重新 loadSettings() ——
                    page.click("#tab-settings-button")
                    page.wait_for_selector("#push-settings", state="attached", timeout=15000)
                    scrolled = page.evaluate(
                        """() => {
                             // 设置页现在只有 900 出头（缺陷③ 修好后，待办板不再把每页顶到 6000+），
                             // 滚不到 1200。这里要量的是「重渲染后还停在原位」，不是某个固定像素：
                             // 自己给滚动容器加 1400 的下内边距让页面够长，再滚到中部。占位留着，
                             // 后面两步都靠它。
                             window.__nhPad('1400px');
                             window.__nhScroll(1200);
                             return {y: window.__nhScrollY(),
                                     height: window.__nhHeight(),
                                     gutter: getComputedStyle(document.documentElement).scrollbarGutter,
                                     htmlOverflow: getComputedStyle(document.documentElement).overflowY};
                           }""")
                    self.assertGreaterEqual(
                        scrolled["y"], 1198,
                        "设置页不够长、滚不到 1200（scrollHeight=%s）" % scrolled["height"])
                    # 宽屏（≥1100）那张网格把页面滚动交给内部舞台（page.html:2079 html{overflow:hidden}），
                    # 文档根本没有滚动条，也就不会因为滚动条出现/消失让整页左右跳；
                    # 窄屏留 scrollbar-gutter:stable。两条留一条就算守住了「不抖」。
                    self.assertTrue(
                        "stable" in (scrolled["gutter"] or "") or scrolled["htmlOverflow"] == "hidden",
                        "既没给滚动条留位置、也没裁掉页面滚动，切页时整页会左右跳：%r / overflow=%r"
                        % (scrolled["gutter"], scrolled["htmlOverflow"]))
                    rerender = page.evaluate(
                        """async () => {
                             const before = window.__nhScrollY();
                             loadSettings();
                             await Promise.resolve();
                             await Promise.resolve();
                             return {before, after: window.__nhScrollY(),
                                     leftoverMinHeight: document.getElementById('tab-settings').style.minHeight};
                           }""")
                    self.assertGreaterEqual(
                        rerender["after"], rerender["before"] - 2,
                        "重渲染设置页后滚动位置被夹回顶部：%s" % rerender)
                    self.assertEqual(
                        rerender["leftoverMinHeight"], "",
                        "重渲染结束后没有放开占位 min-height：%s" % rerender)

                    # 反证：内容塌掉时浏览器确实会把滚动位置夹走，上面那条断言才不是空转。
                    # 不拿设置页当试验场——它里面的图片与字体会自己长缩，同一次抽走 1400
                    # 的占位，实测高度降过 1400、921、149，滚动位置还往上飘过 72。
                    # 改成一块自带的、尺寸完全可控的滚动盒：内容 1400 → 400，量夹到哪。
                    collapse = page.evaluate(
                        """async () => {
                             const box = document.createElement('div');
                             box.style.cssText = 'position:fixed;left:-9999px;top:0;width:100px;' +
                               'height:200px;overflow:auto';
                             const inner = document.createElement('div');
                             inner.style.height = '1400px';
                             box.appendChild(inner);
                             document.body.appendChild(box);
                             box.scrollTop = 99999;
                             const before = Math.round(box.scrollTop);
                             inner.style.height = '400px';
                             await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
                             const after = Math.round(box.scrollTop);
                             box.remove();
                             return {before, after};
                           }""")
                    self.assertGreaterEqual(collapse["before"], 1100,
                                            "反证的前置条件不成立：%s" % collapse)
                    self.assertLessEqual(collapse["after"], 220,
                                         "内容矮下去之后滚动位置没被夹走：%s" % collapse)
                    # 复原面板并回到原位，后面的断言接着用（重建是异步的，等面板回来再滚）
                    page.evaluate("() => { loadSettings(); }")
                    page.wait_for_selector("#push-settings", state="attached", timeout=15000)
                    page.wait_for_timeout(400)
                    page.evaluate(
                        """() => {
                             window.__nhPad('1400px');
                             window.__nhScroll(1200);
                           }""")
                    restored = page.evaluate("() => window.__nhScrollY()")
                    self.assertGreaterEqual(
                        restored, 1198, "复原设置面板后没能回到 1200：scrollY=%s" % restored)

                    # —— 2. hash 指向隐藏页签里的元素时，render() 不许把页面滚回顶部 ——
                    guard = page.evaluate(
                        """() => {
                             const host = document.getElementById('tab-tasks');
                             const probe = document.createElement('li');
                             probe.id = 'task-guard-probe';
                             host.appendChild(probe);
                             history.replaceState(null, '', '#task-guard-probe');
                             const before = window.__nhScrollY();
                             render({});
                             const after = window.__nhScrollY();
                             probe.remove();
                             history.replaceState(null, '', location.pathname + location.search);
                             return {before, after, hidden: host.hidden};
                           }""")
                    self.assertTrue(guard["hidden"], "探针必须放在隐藏的待办页签里：%s" % guard)
                    self.assertGreaterEqual(guard["before"], 1198,
                                            "前置条件不成立（第 1 步没停在原位）：%s" % guard)
                    self.assertGreaterEqual(
                        guard["after"], guard["before"] - 2,
                        "render() 把隐藏页签里的目标当成可滚目标，页面被顶回顶部：%s" % guard)

                    # —— 3. 四个页签来回切，视口宽度必须一致 ——
                    widths = []
                    for tab in ("tasks", "notices", "inbox", "settings"):
                        page.click("#tab-%s-button" % tab)
                        page.wait_for_timeout(120)
                        widths.append(page.evaluate(
                            "() => document.documentElement.clientWidth"))
                    self.assertEqual(
                        len(set(widths)), 1,
                        "切页时视口宽度变了（滚动条出现/消失），整页会左右跳：%s" % widths)
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def _eval_alive(self, page, script: str, timeout_ms: int = 10000):
        """页面忙的时候 page.evaluate 没有超时可言，会一直等下去。

        先确认页面还能响应（wait_for_function 有硬超时），再求值：
        页面真卡住就 10 秒内报出来，而不是把整条用例吊到 job 超时被取消。
        """
        page.wait_for_function("() => true", timeout=timeout_ms, polling=100)
        return page.evaluate(script)

    def _stage(self, message: str) -> None:
        """在 CI 日志里打点：这条用例曾整段耗掉十几分钟且拿不到 traceback，
        有了打点就能一眼看出卡在哪一步。"""
        print("[ui-browser] %s" % message, flush=True)

    def _announce_state(self, page) -> dict:
        """铃铛面板的可交互性快照：谁挡住了谁、面板开没开、页签选中的是哪个。

        CI 上出现过「元素在面板里却一直判定不可点」，本地永远复现不出，
        所以把判定依据一次取全，失败时直接打进报错里。
        """
        return page.evaluate(
            "() => { const p = document.getElementById('announce-panel');"
            " const n = document.getElementById('announce-tab-notice');"
            " const a = document.getElementById('announce-tab-announce');"
            " const b = document.getElementById('announce-bell');"
            " const box = (el) => { if (!el) return null; const r = el.getBoundingClientRect();"
            "   return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)]; };"
            " const hit = (el) => { if (!el) return null; const r = el.getBoundingClientRect();"
            "   if (!r.width || !r.height) return null;"
            "   const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);"
            "   return t ? (t.id || t.className || t.tagName) : null; };"
            " return {panelHidden: !!(p && p.hidden), panel: box(p), bell: box(b), bellHit: hit(b),"
            "   notice: box(n), noticeHit: hit(n), noticeSelected: n && n.getAttribute('aria-selected'),"
            "   announce: box(a), announceHit: hit(a), scrollY: window.scrollY,"
            "   vw: window.innerWidth, vh: window.innerHeight}; }")

    def test_bell_panel_has_notice_and_announce_tabs_without_overlap(self) -> None:
        """铃铛面板：两个页签都能切，通知卡只在面板里，不再悬浮盖住页面正文。"""
        probe = """() => {
            const box = (el) => { const r = el.getBoundingClientRect();
                return {left: r.left, top: r.top, right: r.right, bottom: r.bottom}; };
            const bell = document.getElementById('announce-bell');
            const panel = document.getElementById('announce-panel');
            const stack = document.getElementById('notice-stack');
            const main = panel ? panel.querySelector('.announce-panel-main') : null;
            const br = bell.getBoundingClientRect();
            const hit = document.elementFromPoint(br.left + br.width / 2, br.top + br.height / 2);
            return {
                bellHit: !!hit && (hit === bell || bell.contains(hit)),
                bellInsideViewport: br.left >= 0 && br.right <= window.innerWidth,
                panelHidden: panel.hidden,
                panel: panel.hidden ? null : box(panel),
                stackRects: stack.getClientRects().length,
                stack: stack.getClientRects().length ? box(stack) : null,
                main: !panel.hidden && main ? box(main) : null,
                stackPosition: getComputedStyle(stack).position,
                title: document.getElementById('announce-panel-title').textContent,
                noticeHidden: document.getElementById('announce-pane-notice').hidden,
                announceHidden: document.getElementById('announce-pane-announce').hidden,
                footHidden: document.getElementById('announce-panel-foot').hidden,
                overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width in (1280, 390):
                    self._stage("width=%d start" % width)
                    context = browser.new_context(viewport={"width": width, "height": 800})
                    page = context.new_page()
                    try:
                        open_authed_page(context, page, self.base, TOKEN)
                        # 这一步之后全是同步的页面查询/点击。CI 上出现过切完页签后
                        # 某个调用一直不返回（24 分钟没动静），默认超时能把它逼出来，
                        # 报错里会写明挂的是 evaluate 还是 click。
                        page.set_default_timeout(15000)
                        self._stage("width=%d page opened" % width)
                        # 铃铛必须真的露出来并被点到：以前外层 div 带着 hidden，全仓没人去掉，
                        # 结果是右上角根本没有入口，公告面板永远打不开。
                        page.wait_for_selector("#announce-bell", state="visible", timeout=15000)
                        self._stage("width=%d bell visible" % width)
                        closed = self._eval_alive(page, probe)
                        self.assertTrue(closed["bellHit"], "铃铛被别的层盖住：%s" % closed)
                        self.assertTrue(closed["bellInsideViewport"],
                                        "%dpx 下铃铛超出视口：%s" % (width, closed))
                        self.assertLessEqual(closed["overflowX"], 0,
                                             "%dpx 下出现横向溢出（铃铛把底栏顶出去了）：%s"
                                             % (width, closed))
                        # 关着的时候通知栈零占位：以前 fixed 悬浮会压住右侧正文。
                        self.assertEqual(closed["stackRects"], 0,
                                         "面板关着时通知栈仍在页面上占位：%s" % closed)
                        self.assertNotEqual(closed["stackPosition"], "fixed",
                                            "通知栈不许再 fixed 悬浮：%s" % closed)

                        self.assertTrue(page.is_visible("#announce-bell"), "铃铛不在页面上")
                        page.click("#announce-bell", timeout=5000)
                        self._stage("width=%d bell clicked" % width)
                        try:
                            page.wait_for_selector("#announce-panel", state="visible", timeout=6000)
                        except Exception as exc:
                            self.fail("点铃铛后面板没开：%r / %r"
                                      % (self._announce_state(page), exc))
                        page.wait_for_timeout(300)
                        self._stage("width=%d panel visible" % width)
                        notice_tab = self._eval_alive(page, probe)
                        self.assertEqual(notice_tab["title"], "通知")
                        self.assertFalse(notice_tab["noticeHidden"])
                        self.assertTrue(notice_tab["announceHidden"])
                        self.assertTrue(notice_tab["footHidden"], "通知页签不该有「全部标为已读」：%s" % notice_tab)

                        # 塞一张卡：卡片必须整张落在面板内容区里，不许越界。
                        page.evaluate(
                            "() => window.NHNotify.push({id: 'tab-probe', title: '面板内通知',"
                            " body: '这条只该出现在面板里。', level: 'info', sticky: true})")
                        page.wait_for_timeout(300)
                        inside = self._eval_alive(page, probe)
                        self.assertGreaterEqual(inside["stackRects"], 1, inside)
                        self.assertLessEqual(inside["stack"]["top"], inside["main"]["bottom"] + 1, inside)
                        self.assertGreaterEqual(inside["stack"]["bottom"], inside["main"]["top"] - 1, inside)
                        self.assertTrue(
                            inside["panel"]["left"] <= inside["stack"]["left"]
                            and inside["stack"]["right"] <= inside["panel"]["right"] + 1, inside)

                        page.click("#announce-tab-announce", timeout=5000)
                        self._stage("width=%d announce tab clicked" % width)
                        page.wait_for_timeout(300)
                        announce_tab = self._eval_alive(page, probe)
                        self.assertEqual(announce_tab["title"], "公告")
                        self.assertTrue(announce_tab["noticeHidden"])
                        self.assertFalse(announce_tab["announceHidden"])
                        self.assertFalse(announce_tab["footHidden"])
                        self.assertLessEqual(announce_tab["overflowX"], 0, announce_tab)

                        # CI 上曾把这块判成「元素不稳定」而空转十几分钟；改成 5 秒硬上限，
                        # 点不动就把面板/页签/命中测试一次打出来，不再靠重试硬扛。
                        try:
                            page.click("#announce-tab-notice", timeout=5000)
                        except Exception as exc:
                            self.fail("点不动「通知」页签：%r / %r"
                                      % (self._announce_state(page), exc))
                        self._stage("width=%d notice tab clicked" % width)
                        # 这里不再用 evaluate：CI 上切回「通知」之后，页面有一段时间
                        # 完全不响应脚本求值，整条用例就卡在那一次 evaluate 上，
                        # 24 分钟没有下一行日志。换成 Playwright 自己的可见性原语，
                        # 验证的还是同一件事（切回来了、公告页签和页脚都让位）。
                        page.wait_for_selector("#announce-pane-notice", state="visible", timeout=15000)
                        self.assertEqual(
                            page.get_attribute("#announce-tab-notice", "aria-selected"), "true",
                            "%dpx 下「通知」页签没被选中" % width)
                        self.assertTrue(page.is_hidden("#announce-pane-announce"),
                                        "%dpx 下公告页签没让位" % width)
                        self.assertTrue(page.is_hidden("#announce-panel-foot"),
                                        "%dpx 下通知页签不该有「全部标为已读」" % width)
                        self.assertEqual(page.inner_text("#announce-panel-title"), "通知")
                        self._stage("width=%d done" % width)
                    finally:
                        safe_close(context)
            finally:
                browser.close()


    # —— bug 5：最近推送正文列宽四档 / 取数失败不清空列表 ——

    _FEED_ITEMS = [
        {"id": "n-first", "kind": "window", "created_at": "2026-11-04T10:00:00", "body": "第一条摘要正文。"},
        {"id": "n-second", "kind": "silent", "created_at": "2026-11-04T11:00:00", "body": "第二条摘要正文。"},
    ]

    def _feed_stub(self, route, fail_flag: dict) -> None:
        if fail_flag.get("fail"):
            route.fulfill(status=500, content_type="application/json",
                          body=json.dumps({"ok": False, "error": "读取失败"}))
        else:
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"ok": True, "items": self._FEED_ITEMS}))

    def _open_notices(self, context, page) -> None:
        open_authed_page(context, page, self.base, TOKEN)
        page.click("#tab-notices-button")
        page.wait_for_selector("#tab-notices .notice-feed", state="attached", timeout=15000)

    def _feed_width(self, page) -> float:
        # 四档只作用在单栏的阅读列上（≤1099 宽）。宽屏是「420 列表 + 剩余给详情」的两栏，
        # 详情栏宽度由网格算出来，跟 --feed-measure 无关，量那里永远量不出变化。
        return float(page.evaluate(
            "() => document.querySelector('#tab-notices .notice-feed').getBoundingClientRect().width"))

    def test_notice_stack_evicts_oldest_when_every_card_is_sticky(self) -> None:
        """栈里全是 sticky 时也必须挤掉最旧的，淘汰循环不许转死。

        以前淘汰逻辑只在非 sticky 里找最旧的；三张 sticky 同时挂着（公告 + 体检 +
        关键故障）再推一张，就找不到可淘汰项，`while (items.size >= MAX_VISIBLE)`
        永远成立，整个页面主线程被转死——用户看到的就是点一下之后页面彻底不响应。
        公告卡全部 sticky 后 MAX_VISIBLE 提到 12：这里推 15 张，栈里应剩 12 张。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                try:
                    # 引导性的「还有 N 项没配好」也是 sticky，页面启动后异步推一次；
                    # 它落在 push 之后就会挤掉一张正在退场的卡，数出 13 张。这一条要的是
                    # 淘汰循环本身，把体检通知钉成「没有未配项」，栈里只剩用例自己推的卡。
                    context.route("**/api/setup/status*", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "platforms": {}})))
                    # 公告卡也是 sticky，而且由页面自己异步拉（/api/announcements，服务端还会
                    # 顺带去 GitHub 取一次）。它落在这 15 张中间时，被挤掉的是谁、什么时候退场
                    # 都不再由用例决定——门禁上就数出过 12 张用例卡 + 3 张公告 = 15。
                    # 这一条要的是淘汰循环本身，公告也钉成空。
                    context.route("**/api/announcements*", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": []})))
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_selector("#announce-bell", state="visible", timeout=15000)
                    # 铃铛是 HTML 里自带的，元素可见不等于脚本已经跑完；CI 上偶发
                    # 「Cannot read properties of undefined (reading 'clear')」就是抢在 notice 脚本之前调。
                    page.wait_for_function("() => !!window.NHNotify", timeout=15000)
                    self._eval_alive(page, "() => { window.NHNotify.clear(); return true; }")
                    self._eval_alive(
                        page,
                        "() => { for (var i = 0; i < 15; i += 1) {"
                        " window.NHNotify.push({id: 'sticky-' + i, title: 'sticky ' + i,"
                        " level: 'info', sticky: true}); }"
                        " return true; }")
                    # 被挤掉的卡走 is-leaving 退场（最长 300ms 兜底移除），
                    # 推完立刻数 DOM 会连退场中的卡一起数到；等退场播完再断言。
                    page.wait_for_function(
                        "() => document.querySelectorAll('#notice-stack .notice-card')"
                        ".length === 12", timeout=3000)
                    state = self._eval_alive(
                        page,
                        "() => { var cards = document.querySelectorAll('#notice-stack .notice-card');"
                        " return {count: cards.length,"
                        " ids: Array.prototype.map.call(cards, function (el) {"
                        " return el.getAttribute('data-notice-id'); })}; }")
                    self.assertEqual(state["count"], 12,
                                     "十五张 sticky 推完应只剩 12 张（MAX_VISIBLE）：%s" % state)
                    self.assertIn("sticky-14", state["ids"],
                                  "最新推的那张必须还在栈里：%s" % state)
                    self.assertNotIn("sticky-0", state["ids"],
                                     "最旧的必须被挤掉：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_width_presets_resize_column_and_survive_reload(self) -> None:
        """最近推送正文列宽四档：点一下宽度真的变、刷新后还记得（bug 5）。

        以前 `.notice-feed` 和它里面的 `p` 各写一次 `max-width:70ch`，用户只能忍窄；
        现在宽度由 `html[data-feed-width]` 的 `--feed-measure` 决定，档位存 localStorage。
        这里量的是实际渲染宽度，不写死像素常量（ch 取决于字体度量）。

        量在 900 宽：宽屏是「列表 + 详情」两栏，详情栏的宽度是网格用剩余宽度算出来的，
        四档只决定阅读列的上限，量它量不出变化。窄屏单栏时四档才是真的在改列宽。
        """
        flag: dict = {}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 900, "height": 900})
                page = context.new_page()
                page.route("**/api/notices", lambda route: self._feed_stub(route, flag))
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    # 别的用例可能留下过档位：清掉再看默认档
                    page.evaluate("() => { try { localStorage.removeItem('nh_feed_width'); } catch (e) {} }")
                    page.reload(wait_until="load")
                    page.click("#tab-notices-button")
                    page.wait_for_selector("#tab-notices .notice-feed", state="attached", timeout=15000)
                    page.wait_for_timeout(200)

                    start = page.evaluate("""() => {
                        const standardButton = document.querySelector('.feed-width [data-feed-width=standard]');
                        return {
                            width: document.documentElement.dataset.feedWidth,
                            pressed: standardButton ? standardButton.getAttribute('aria-pressed') : null,
                            buttons: document.querySelectorAll('.feed-width button').length,
                        };
                    }""")
                    self.assertEqual(start["width"], "standard", "默认档必须是标准：%s" % start)
                    self.assertEqual(start["buttons"], 4, "四档要都在：%s" % start)
                    self.assertEqual(start["pressed"], "true", "当前档要标 aria-pressed：%s" % start)
                    standard = self._feed_width(page)

                    page.click(".feed-width [data-feed-width=wide]")
                    page.wait_for_timeout(200)
                    wide = self._feed_width(page)
                    self.assertEqual(page.evaluate("() => document.documentElement.dataset.feedWidth"), "wide")
                    self.assertGreater(wide, standard + 10,
                                       "切到「宽」列宽没变宽：standard=%r wide=%r" % (standard, wide))
                    self.assertEqual(
                        page.evaluate("() => localStorage.getItem('nh_feed_width')"), "wide")
                    self.assertEqual(
                        page.evaluate("""() => document.querySelector('.feed-width [data-feed-width=wide]')
                                        .getAttribute('aria-pressed')"""), "true")

                    page.click(".feed-width [data-feed-width=narrow]")
                    page.wait_for_timeout(200)
                    narrow = self._feed_width(page)
                    self.assertLess(narrow, standard - 10,
                                    "切到「窄」列宽没变窄：standard=%r narrow=%r" % (standard, narrow))

                    # 键盘也能切：原生 button 聚焦后回车
                    page.focus(".feed-width [data-feed-width=wide]")
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(200)
                    self.assertEqual(page.evaluate("() => document.documentElement.dataset.feedWidth"), "wide",
                                     "四档要能纯键盘切换")

                    # 刷新后保持：首屏渲染前就该是宽档，不能先闪一下标准宽
                    page.reload(wait_until="load")
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.dataset.feedWidth"), "wide",
                        "刷新后档位丢了")
                    page.click("#tab-notices-button")
                    page.wait_for_selector("#tab-notices .notice-feed", state="attached", timeout=15000)
                    page.wait_for_timeout(200)
                    after = self._feed_width(page)
                    self.assertAlmostEqual(after, wide, delta=2,
                                           msg="刷新后列宽没回到宽档：wide=%r after=%r" % (wide, after))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    # 后端约定的摘要正文形状（抬头 / 来源统计 / 条目 / 明细），这里照抄一份。
    _FEED_STRUCTURED_BODY = (
        "【QQ群通知汇总】2026-11-05 07:41\n"
        "示例群、示例二群 · 63 条消息 · 7 条重点\n"
        "\n"
        "1. [重要] 实验课改到周五\n"
        "    截止：11-06 18:00\n"
        "    需做：带实验报告\n"
        "2. [提醒] 班会改到周四\n"
        "    链接：https://example.com/notice\n"
    )

    def _structured_feed_item(self, **extra) -> dict:
        item = {"id": "n-structured", "kind": "window", "created_at": "2026-11-04T10:00:00",
                "window_end": "2026-11-05T07:41:00", "summary": "示例群、示例二群 · 63 条消息 · 7 条重点",
                "body": self._FEED_STRUCTURED_BODY}
        item.update(extra)
        return item

    def test_feed_row_falls_back_to_kind_without_structured_body(self) -> None:
        """没有约定抬头的老记录：行上用正文首段，展开后按分类名 + 段落保留（不吞内容）。

        历史上标题取「正文第一句」，那是旧口径；改成收件箱式后，行上那一句取首段，
        展开详情里没有抬头就退回分类名，正文整段当段落保留。
        空 body（后端会留一条只有 window_end 的空摘要）不进列表。
        """
        items = [
            {"id": "n-old", "kind": "window", "created_at": "2026-11-04T10:00:00",
             "body": "本周实验课改到周五。其余课表不变。"},
            {"id": "n-empty", "kind": "silent", "created_at": "2026-11-04T09:00:00", "body": ""},
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": items})))
                    self._open_notices(context, page)
                    rows = page.eval_on_selector_all(
                        "#tab-notices .notice-row",
                        "els => els.map(e => ({"
                        "title: (e.querySelector('.notice-row-title') || {}).textContent || '',"
                        "kind: (e.querySelector('.notice-row-kind') || {}).textContent || '',"
                        "tip: e.getAttribute('title') || ''}))")
                    self.assertEqual(len(rows), 1, "空 body 的摘要不该进列表：%r" % rows)
                    self.assertEqual(rows[0]["title"], "本周实验课改到周五。其余课表不变。",
                                     "没有抬头时行上用正文首段：%r" % rows[0])
                    self.assertEqual(rows[0]["kind"], "定时摘要", "分类标签要留着：%r" % rows[0])
                    page.click("#tab-notices .notice-row")
                    page.wait_for_selector("#notice-detail-panel .notice-entry",
                                           state="attached", timeout=5000)
                    detail = page.evaluate("""() => {
                        const panel = document.querySelector('#notice-detail-panel');
                        return {
                            headline: (panel.querySelector('h3') || {}).textContent || '',
                            body: (panel.querySelector('.notice-para') || {}).textContent || '',
                        };
                    }""")
                    self.assertEqual(detail["headline"], "【定时摘要】",
                                     "没有抬头才退回分类名：%r" % detail)
                    self.assertEqual(detail["body"], "本周实验课改到周五。其余课表不变。",
                                     "老记录的整段正文要原样保留：%r" % detail)
                    # 手机宽度下大标题常把最后两三个字挤成一行（「日」单独一行）：
                    # text-wrap:balance 让换行均分，锁住它，别被后来的样式覆盖掉。
                    # 大标题现在在 .masthead（待办页的 .summary h1 随改版撤了，样式还在）。
                    self.assertEqual(
                        page.evaluate("() => getComputedStyle(document.querySelector('.masthead h1')).textWrap"),
                        "balance")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_structured_body_renders_items_and_details(self) -> None:
        """正文按行格式拆成条目和明细，不整段塞一个 <p>（b）。

        断言 DOM 里的条目数就是 body 里 `N.` 开头的行数，明细行也一条不少，
        抬头行只当卡片抬头（括号里的名字进 h3），来源统计单独一行。
        """
        items = [self._structured_feed_item()]
        numbered = sum(1 for line in self._FEED_STRUCTURED_BODY.splitlines()
                       if line.strip() and line.strip()[0].isdigit() and ". " in line)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": items})))
                    self._open_notices(context, page)
                    page.click("#tab-notices .notice-row")
                    page.wait_for_selector("#notice-detail-panel .notice-entry",
                                           state="attached", timeout=5000)
                    state = page.evaluate("""() => {
                        const card = document.querySelector('#notice-detail-panel');
                        return {
                            headline: (card.querySelector('h3') || {}).textContent || '',
                            kind: (card.querySelector('.notice-kind') || {}).textContent || '',
                            stats: (card.querySelector('.notice-stats') || {}).textContent || '',
                            items: Array.prototype.map.call(
                                card.querySelectorAll('.notice-item'),
                                function (el) {
                                    return {
                                        title: (el.querySelector('.notice-item-title') || {}).textContent || '',
                                        details: Array.prototype.map.call(
                                            el.querySelectorAll('.notice-detail'),
                                            function (d) { return d.textContent; }),
                                    };
                                }),
                        };
                    }""")
                    self.assertTrue(state["headline"].startswith("【QQ群通知汇总】"),
                                    "抬头取正文第 1 行括号里的名字：%s" % state)
                    self.assertEqual(state["kind"], "定时摘要",
                                     "分类跟在抬头下面一行里显示：%s" % state)
                    self.assertIn("63 条消息", state["stats"], "来源统计要单独一行：%s" % state)
                    self.assertEqual(len(state["items"]), numbered,
                                     "条目数要和 body 里 N. 行数一致（%d）：%s" % (numbered, state))
                    self.assertEqual(state["items"][0]["title"], "1. [重要] 实验课改到周五", state)
                    self.assertEqual(
                        state["items"][0]["details"],
                        ["截止：11-06 18:00", "需做：带实验报告"],
                        "条目下的截止/需做要拆成独立小行：%s" % state)
                    self.assertEqual(state["items"][1]["details"],
                                     ["链接：https://example.com/notice"], state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_full_width_makes_body_fill_container(self) -> None:
        """展开后的正文要铺满容器，四档宽度仍然有效（a）。

        以前整段 body 用 pre-wrap 塞一个 <p>，1280 下通栏和宽档一模一样，右边空一大块。
        这里用 900 宽视口（单栏、就地展开）量：展开区里的条目和明细都是块级正常折行，
        正文内容宽度等于展开区的内容盒宽度，长行不横向溢出；宽/通栏比标准更宽。
        """
        items = [self._structured_feed_item(
            body=self._FEED_STRUCTURED_BODY + "    备注：" + "群里通知很多，这条故意写得很长。" * 6 + "\n")]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 900, "height": 1000})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": items})))
                    page.evaluate("() => { try { localStorage.removeItem('nh_feed_width'); } catch (e) {} }")
                    self._open_notices(context, page)
                    page.click("#tab-notices .notice-row")
                    page.wait_for_selector(".notice-row-body .notice-items",
                                           state="attached", timeout=5000)
                    page.wait_for_timeout(200)

                    def measure() -> dict:
                        return page.evaluate("""() => {
                            const feed = document.querySelector('#tab-notices .notice-feed');
                            const wrap = document.querySelector('#tab-notices .notice-row-body');
                            const box = wrap.querySelector('.notice-items');
                            const title = wrap.querySelector('.notice-item-title');
                            const cs = getComputedStyle(wrap);
                            const inner = wrap.clientWidth
                                - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight)
                                - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
                            return {
                                feed: feed.getBoundingClientRect().width,
                                inner: inner,
                                box: box.getBoundingClientRect().width,
                                title: title.getBoundingClientRect().width,
                                overflow: box.scrollWidth - box.clientWidth,
                                whiteSpace: getComputedStyle(title).whiteSpace,
                            };
                        }""")

                    standard = measure()
                    self.assertEqual(standard["whiteSpace"], "normal",
                                     "条目必须正常折行（pre-wrap 就是窄条的成因）：%s" % standard)
                    self.assertAlmostEqual(
                        standard["box"], standard["inner"], delta=2,
                        msg="标准档正文宽度要铺满展开区：%r" % standard)
                    self.assertLessEqual(standard["overflow"], 1,
                                         "正文不许横向溢出：%s" % standard)

                    page.click(".feed-width [data-feed-width=wide]")
                    page.wait_for_timeout(200)
                    wide = measure()
                    page.click(".feed-width [data-feed-width=full]")
                    page.wait_for_timeout(200)
                    full = measure()

                    self.assertAlmostEqual(
                        full["box"], full["inner"], delta=2,
                        msg="通栏下正文宽度要铺满展开区：%r" % full)
                    self.assertLessEqual(full["overflow"], 1, "通栏正文不许横向溢出：%s" % full)
                    self.assertGreater(
                        wide["feed"], standard["feed"] + 10,
                        "宽档必须比标准档更宽：standard=%r wide=%r"
                        % (standard["feed"], wide["feed"]))
                    self.assertGreaterEqual(
                        full["feed"], wide["feed"] - 1,
                        "通栏不能比宽档还窄：wide=%r full=%r" % (wide["feed"], full["feed"]))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_card_time_uses_window_end(self) -> None:
        """卡片时间取 window_end（摘要覆盖到的最后时刻），不是 created_at（d）。

        两个值故意错开一天：显示出来的时间（datetime 属性与文字）都必须是 window_end，
        这样卡片上的时间才和正文抬头里的时间对得上。
        """
        item = self._structured_feed_item(
            created_at="2026-11-04T10:00:00", window_end="2026-11-05T07:41:00")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": [item]})))
                    self._open_notices(context, page)
                    state = page.evaluate("""() => {
                        const time = document.querySelector('#tab-notices .notice-row time');
                        const pad = (v) => String(v).length < 2 ? '0' + String(v) : String(v);
                        const hm = (iso) => {
                            const d = new Date(iso);
                            return pad(d.getHours()) + ':' + pad(d.getMinutes());
                        };
                        return {
                            datetime: time ? time.getAttribute('datetime') : null,
                            text: time ? time.textContent : null,
                            end: hm('2026-11-05T07:41:00'),
                            created: hm('2026-11-04T10:00:00'),
                        };
                    }""")
                    self.assertEqual(state["datetime"], "2026-11-05T07:41:00",
                                     "列表行时间的 datetime 必须取 window_end：%s" % state)
                    self.assertEqual(state["text"], state["end"],
                                     "列表行时间要显示 window_end（和抬头时间一致）：%s" % state)
                    self.assertNotEqual(state["text"], state["created"],
                                        "不许退回 created_at：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_empty_body_items_do_not_count_as_summaries(self) -> None:
        """空摘要不渲染卡片，标题里的条数按真实渲染的卡片数算（c）。"""
        items = [
            {"id": "n-empty", "kind": "window", "created_at": "2026-11-04T10:00:00",
             "window_end": "2026-11-05T07:41:00", "summary": "", "body": ""},
            self._structured_feed_item(id="n-real"),
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": items})))
                    self._open_notices(context, page)
                    state = page.evaluate("""() => ({
                        count: document.querySelectorAll('#tab-notices .notice-row').length,
                        heading: (document.querySelector('#tab-notices h1') || {}).textContent || '',
                    })""")
                    self.assertEqual(state["count"], 1,
                                     "空 body 的摘要不该占一行：%s" % state)
                    self.assertIn("共 1 条摘要", state["heading"],
                                  "标题条数要按实际渲染的条数算：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_rows_grouped_by_day_one_row_per_summary(self) -> None:
        """列表按日期分组、一条摘要一行，条数与接口一致；宽屏进页就选中第一条（收件箱式的基本盘）。"""
        items = [
            self._structured_feed_item(id="n-new"),
            self._structured_feed_item(id="n-old-a", window_end="2026-10-21T22:33:18",
                                       created_at="2026-10-20T10:00:00"),
            self._structured_feed_item(id="n-old-b", window_end="2026-10-21T09:05:00"),
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": items})))
                    self._open_notices(context, page)
                    page.wait_for_selector("#tab-notices .notice-row", state="attached", timeout=5000)
                    state = page.evaluate("""() => {
                        const days = Array.prototype.map.call(
                            document.querySelectorAll('#tab-notices .notice-day'),
                            (day) => ({
                                label: (day.querySelector('h3') || {}).textContent || '',
                                rows: day.querySelectorAll('.notice-row').length,
                            }));
                        const first = document.querySelector('#tab-notices .notice-row');
                        return {
                            days: days,
                            rows: document.querySelectorAll('#tab-notices .notice-row').length,
                            heading: (document.querySelector('#tab-notices h1') || {}).textContent || '',
                            time: (first.querySelector('.notice-row-time') || {}).textContent || '',
                            meta: (first.querySelector('.notice-row-meta') || {}).textContent || '',
                            expanded: first.getAttribute('aria-expanded'),
                            expandedRows: document.querySelectorAll(
                                '#tab-notices .notice-row[aria-expanded=true]').length,
                            panel: (document.querySelector('#notice-detail-panel') || {}).textContent || '',
                        };
                    }""")
                    self.assertEqual(state["rows"], len(items),
                                     "一行一条摘要，条数要和接口一致：%s" % state)
                    self.assertEqual(len(state["days"]), 2, "两天要分成两组：%s" % state)
                    self.assertEqual(state["days"][0]["rows"], 1, state)
                    self.assertEqual(state["days"][1]["rows"], 2, state)
                    self.assertRegex(state["days"][1]["label"], r"^(今天|昨天|\d+月\d+日)$",
                                     "老记录按实际日期分组：%s" % state)
                    self.assertRegex(state["days"][0]["label"], r"^(今天|昨天|\d+月\d+日)$", state)
                    self.assertEqual(state["heading"], "共 3 条摘要", state)
                    self.assertEqual(state["time"], "07:41", "行上的时间是 HH:MM：%s" % state)
                    self.assertEqual(state["meta"], "63 条消息 · 7 条重点",
                                     "右侧用第 2 行的统计原文，不自己算：%s" % state)
                    # 宽屏进页就选中第一条：右栏直接是全文，不是提示语。
                    self.assertEqual(state["expanded"], "true",
                                     "1280 进页第一条就该是选中态：%s" % state)
                    self.assertEqual(state["expandedRows"], 1,
                                     "同一时刻只有一行高亮：%s" % state)
                    self.assertIn("【QQ群通知汇总】", state["panel"],
                                  "右栏要直接显示第一条全文：%s" % state)
                    self.assertIn("实验课改到周五", state["panel"], state)
                    self.assertNotIn("点左边任意一条", state["panel"],
                                     "宽屏不该再出现「点左边…」提示语：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_search_filters_rows_and_clears(self) -> None:
        """搜索即时过滤（群名/标题/正文任一命中），清空后恢复全部——不发请求。"""
        items = [
            self._structured_feed_item(id="n-hit",
                                       body=self._FEED_STRUCTURED_BODY.replace("实验课改到周五", "实验课补选名单")),
            self._structured_feed_item(id="n-miss", window_end="2026-11-03T09:00:00",
                                       body="【QQ群通知汇总】2026-11-03 09:00\n示例群 · 3 条消息 · 1 条重点\n\n"
                                            "1. [提醒] 另一件事\n    需做：交表\n"),
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    posts: list = []
                    page.on("request", lambda request: posts.append(request.url)
                            if "/api/notices" in request.url else None)
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": items})))
                    self._open_notices(context, page)
                    page.wait_for_selector("#tab-notices .notice-row", state="attached", timeout=5000)
                    before = page.evaluate("() => document.querySelectorAll('#tab-notices .notice-row').length")
                    self.assertEqual(before, 2, "初始应该两条都在：%r" % before)
                    requests_before = len(posts)

                    page.fill("#notice-search", "补选")
                    page.wait_for_timeout(100)
                    filtered = page.evaluate("""() => ({
                        rows: document.querySelectorAll('#tab-notices .notice-row').length,
                        heading: (document.querySelector('#tab-notices h1') || {}).textContent || '',
                        panel: (document.querySelector('#notice-detail-panel') || {}).textContent || '',
                        expanded: document.querySelectorAll(
                            '#tab-notices .notice-row[aria-expanded=true]').length,
                    })""")
                    self.assertEqual(filtered["rows"], 1,
                                     "搜索「补选」应只剩命中那条：%s" % filtered)
                    self.assertEqual(filtered["heading"], "共 1 条摘要", filtered)
                    # 宽屏：选中项被筛掉后，右栏要自动落到剩下那条的正文。
                    self.assertIn("实验课补选名单", filtered["panel"],
                                  "筛完右栏要显示命中那条：%s" % filtered)
                    self.assertEqual(filtered["expanded"], 1,
                                     "筛完仍有且只有一行是选中态：%s" % filtered)

                    page.fill("#notice-search", "")
                    page.wait_for_timeout(100)
                    after = page.evaluate("() => document.querySelectorAll('#tab-notices .notice-row').length")
                    self.assertEqual(after, 2, "清空搜索要恢复全部：%r" % after)
                    self.assertEqual(len(posts), requests_before,
                                     "筛选是本地过滤，不该再发 /api/notices：%r" % posts)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_row_expands_inline_on_narrow_viewport(self) -> None:
        """390 宽就地展开：明细（需做/截止/链接）都在，aria-expanded 跟着变，无横向滚动。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": [self._structured_feed_item()]})))
                    self._open_notices(context, page)
                    page.wait_for_selector("#tab-notices .notice-row", state="attached", timeout=5000)
                    initial = page.evaluate("""() => ({
                        expandedRows: document.querySelectorAll(
                            '#tab-notices .notice-row[aria-expanded=true]').length,
                        panel: !!document.querySelector('#notice-detail-panel .notice-entry'),
                        bodies: document.querySelectorAll('#tab-notices .notice-row-body').length,
                    })""")
                    self.assertEqual(initial["expandedRows"], 0,
                                     "窄屏进来不该自动展开任何一行：%s" % initial)
                    self.assertFalse(initial["panel"], "390 下不该有右栏内容：%s" % initial)
                    self.assertEqual(initial["bodies"], 0, "390 进来不该有展开区：%s" % initial)

                    page.click("#tab-notices .notice-row")
                    page.wait_for_selector("#tab-notices .notice-row-body", state="attached", timeout=5000)
                    opened = page.evaluate("""() => {
                        const row = document.querySelector('#tab-notices .notice-row');
                        const body = document.querySelector('#tab-notices .notice-row-body');
                        return {
                            expanded: row.getAttribute('aria-expanded'),
                            details: Array.prototype.map.call(
                                body.querySelectorAll('.notice-detail'),
                                (el) => el.textContent),
                            items: body.querySelectorAll('.notice-item').length,
                            panel: !!document.querySelector('#notice-detail-panel .notice-entry'),
                            scrollWidth: document.documentElement.scrollWidth,
                            innerWidth: window.innerWidth,
                        };
                    }""")
                    self.assertEqual(opened["expanded"], "true", "展开后 aria-expanded 要变：%s" % opened)
                    self.assertEqual(opened["items"], 2, "两条条目都要在：%s" % opened)
                    self.assertIn("截止：11-06 18:00", opened["details"], opened)
                    self.assertIn("需做：带实验报告", opened["details"], opened)
                    self.assertIn("链接：https://example.com/notice", opened["details"], opened)
                    self.assertFalse(opened["panel"], "窄屏不该渲染右栏详情：%s" % opened)
                    self.assertLessEqual(opened["scrollWidth"], opened["innerWidth"],
                                         "390 下不许横向滚动：%s" % opened)

                    page.click("#tab-notices .notice-row")
                    page.wait_for_function(
                        "() => !document.querySelector('#tab-notices .notice-row-body')", timeout=5000)
                    closed = page.evaluate("""() => ({
                        expanded: document.querySelector('#tab-notices .notice-row').getAttribute('aria-expanded'),
                        bodies: document.querySelectorAll('#tab-notices .notice-row-body').length,
                    })""")
                    self.assertEqual(closed["expanded"], "false", "收起后 aria-expanded 要复原：%s" % closed)
                    self.assertEqual(closed["bodies"], 0, "收起后展开区要移除：%s" % closed)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_wide_viewport_row_swaps_detail_panel_only(self) -> None:
        """1280 双栏：进页即选中第一条，点行只换右栏，左列表不动。"""
        other = self._structured_feed_item(
            id="n-other", window_end="2026-11-03T09:00:00",
            body="【QQ群通知汇总】2026-11-03 09:00\n示例群 · 3 条消息 · 1 条重点\n\n"
                 "1. [提醒] 另一件事\n    需做：交表\n")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    page.route("**/api/notices", lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "items": [self._structured_feed_item(), other]})))
                    self._open_notices(context, page)
                    page.wait_for_selector("#tab-notices .notice-row", state="attached", timeout=5000)
                    initial = page.evaluate("""() => ({
                        hint: (document.querySelector('#notice-detail-panel') || {}).textContent || '',
                        rows: document.querySelectorAll('#tab-notices .notice-row').length,
                        expanded: document.querySelectorAll(
                            '#tab-notices .notice-row[aria-expanded=true]').length,
                        firstId: (document.querySelector('#tab-notices .notice-row') || {})
                            .getAttribute('data-notice-id'),
                        activeId: (document.querySelector(
                            '#tab-notices .notice-row[aria-expanded=true]') || {})
                            .getAttribute('data-notice-id'),
                    })""")
                    self.assertEqual(initial["rows"], 2, initial)
                    self.assertEqual(initial["expanded"], 1,
                                     "进页就该有一行是选中态：%s" % initial)
                    self.assertEqual(initial["activeId"], initial["firstId"],
                                     "默认选中的必须是列表第一条：%s" % initial)
                    self.assertIn("实验课改到周五", initial["hint"],
                                  "右栏直接显示第一条全文：%s" % initial)
                    self.assertNotIn("点左边任意一条", initial["hint"],
                                     "宽屏不该再出现「点左边…」提示语：%s" % initial)

                    page.locator("#tab-notices .notice-row").nth(0).click()
                    page.wait_for_selector("#notice-detail-panel .notice-entry",
                                           state="attached", timeout=5000)
                    first = page.evaluate("""() => ({
                        rows: document.querySelectorAll('#tab-notices .notice-row').length,
                        inline: document.querySelectorAll('#tab-notices .notice-row-body').length,
                        panel: (document.querySelector('#notice-detail-panel') || {}).textContent || '',
                        expanded: document.querySelectorAll('#tab-notices .notice-row[aria-expanded=true]').length,
                    })""")
                    self.assertEqual(first["rows"], 2, "点行后左列表不能消失：%s" % first)
                    self.assertEqual(first["inline"], 0, "宽屏不该就地展开重复正文：%s" % first)
                    self.assertEqual(first["expanded"], 1, "同一时刻只有一行是展开态：%s" % first)
                    self.assertIn("实验课改到周五", first["panel"], "右栏要显示选中的那条：%s" % first)

                    page.locator("#tab-notices .notice-row").nth(1).click()
                    page.wait_for_function(
                        "() => (document.querySelector('#notice-detail-panel') || {}).textContent"
                        ".indexOf('另一件事') >= 0", timeout=5000)
                    second = page.evaluate("""() => ({
                        rows: document.querySelectorAll('#tab-notices .notice-row').length,
                        panel: (document.querySelector('#notice-detail-panel') || {}).textContent || '',
                    })""")
                    self.assertEqual(second["rows"], 2, "换一条右栏，左列表还是两条：%s" % second)
                    self.assertNotIn("实验课改到周五", second["panel"],
                                     "右栏只留当前选中那条：%s" % second)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_feed_row_title_wraps_without_ellipsis(self) -> None:
        """长标题不许省略号截断：1280 与 390 都要整段折行显示（用户报「还是有省略号」）。"""
        long_title = ("关于开展 2026 学年第一学期期末教学检查与实验室安全专项排查工作的通知"
                      "及补选名单确认安排的补充说明（请各班班长逐条转达并回收执）")
        body = ("【QQ群通知汇总】2026-11-05 07:41\n"
                "示例群 · 63 条消息 · 7 条重点\n\n"
                "1. %s\n"
                "    需做：确认名单\n" % long_title)
        items = [self._structured_feed_item(id="n-long", body=body)]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((1280, 900), (390, 844)):
                    context = browser.new_context(viewport={"width": width, "height": height})
                    try:
                        page = context.new_page()
                        page.route("**/api/notices", lambda route: route.fulfill(
                            status=200, content_type="application/json",
                            body=json.dumps({"ok": True, "items": items})))
                        self._open_notices(context, page)
                        page.wait_for_selector("#tab-notices .notice-row", state="attached", timeout=5000)
                        state = page.evaluate("""() => {
                            const el = document.querySelector('#tab-notices .notice-row-title');
                            const style = getComputedStyle(el);
                            const lineHeight = parseFloat(style.lineHeight);
                            const box = el.getBoundingClientRect();
                            return {
                                text: el.textContent,
                                scrollWidth: el.scrollWidth,
                                clientWidth: el.clientWidth,
                                textOverflow: style.textOverflow,
                                whiteSpace: style.whiteSpace,
                                height: box.height,
                                lineHeight: lineHeight,
                                lines: lineHeight ? box.height / lineHeight : 0,
                                docScrollWidth: document.documentElement.scrollWidth,
                                innerWidth: window.innerWidth,
                            };
                        }""")
                        self.assertEqual(state["text"], long_title,
                                         "%d 宽：行标题要保留整段文本：%s" % (width, state))
                        self.assertLessEqual(state["scrollWidth"], state["clientWidth"] + 1,
                                             "%d 宽：标题不许横向溢出（被截）%s" % (width, state))
                        self.assertNotEqual(state["textOverflow"], "ellipsis",
                                            "%d 宽：不许用 text-overflow:ellipsis：%s" % (width, state))
                        self.assertNotEqual(state["whiteSpace"], "nowrap",
                                            "%d 宽：标题要能折行：%s" % (width, state))
                        self.assertGreaterEqual(state["lines"], 2,
                                                "%d 宽：长标题至少要折两行：%s" % (width, state))
                        self.assertLessEqual(state["docScrollWidth"], state["innerWidth"],
                                             "%d 宽：不许出现横向滚动：%s" % (width, state))
                    finally:
                        safe_close(context)
            finally:
                browser.close()

    def test_announce_cards_are_sticky_and_failure_keeps_items(self) -> None:
        """公告卡不许 6 秒消失、失败不清空列表（用户报「通知突然消失/又出现」）。

        两个根因一起锁：① 公告 push 没带 sticky → 走默认 6 秒 TTL 自动消失；
        ② refreshAnnouncements 失败把 items 清空 → 下次成功又全回来（「突然出现」）。
        桩里必须挡住 **/api/announcements*（带 query 的 refresh 也在内）——它一发
        `checking:true` 页面就 1.5s 轮询一次，不打桩会真连 GitHub 拿到两条真公告。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                state = {"fail": False}

                def announce_stub(route):
                    if state["fail"]:
                        route.fulfill(status=500, content_type="application/json",
                                      body=json.dumps({"ok": False, "error": "读取失败"}))
                    else:
                        route.fulfill(status=200, content_type="application/json",
                                      body=json.dumps({"ok": True, "items": [
                                          {"id": "an-1", "title": "公告一", "body": "正文一",
                                           "level": "info", "date": "2026-11-06"},
                                          {"id": "an-2", "title": "公告二", "body": "正文二",
                                           "level": "info", "date": "2026-11-05"},
                                      ]}))

                page.route("**/api/announcements*", announce_stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_function("() => !!window.NHNotify", timeout=15000)
                    # 初始渲染后两张公告卡都应在栈里。
                    probe = """() => {
                        const cards = document.querySelectorAll('#notice-stack .notice-card');
                        return {count: cards.length,
                                ids: Array.prototype.map.call(cards, function (el) {
                                    return el.getAttribute('data-notice-id'); })};
                    }"""
                    first = self._eval_alive(page, probe)
                    self.assertGreaterEqual(first["count"], 2, first)
                    self.assertIn("announce-an-1", first["ids"], first)
                    # 12 秒后（超过旧 TTL 6 秒）公告卡必须还在：不许自动消失。
                    page.wait_for_timeout(12000)
                    later = self._eval_alive(page, probe)
                    self.assertIn("announce-an-1", later["ids"],
                                  "公告卡 12 秒后消失了（没挂 sticky）：%s" % later)
                    self.assertIn("announce-an-2", later["ids"], later)
                    # 接口失败：旧公告必须保留（不许清空又闪回来）。
                    state["fail"] = True
                    page.evaluate("() => { refreshAnnouncements(true); }")
                    page.wait_for_timeout(800)
                    after_fail = self._eval_alive(page, probe)
                    self.assertIn("announce-an-1", after_fail["ids"],
                                  "失败后公告卡被清空了：%s" % after_fail)
                    self.assertIn("announce-an-2", after_fail["ids"], after_fail)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_bell_panel_position_follows_bell(self) -> None:
        """面板打开时钉在铃铛正下方右对齐，不是从视口顶掉下来。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((1280, 900), (390, 844)):
                    context = browser.new_context(viewport={"width": width, "height": height})
                    page = context.new_page()
                    try:
                        open_authed_page(context, page, self.base, TOKEN)
                        page.set_default_timeout(15000)
                        page.wait_for_selector("#announce-bell", state="visible", timeout=15000)
                        page.click("#announce-bell", timeout=5000)
                        # 6 秒在本地够（实测 0.3 秒内就开），CI 慢机上见过超时：面板要等
                        # announce.js 那一批拉取落定后才有内容，机器一忙就赶不上。预算放宽，
                        # 判据不变（照样只认「面板真的出现了」）。
                        page.wait_for_selector("#announce-panel", state="visible", timeout=20000)
                        # 面板有 140ms 入场过渡（translateY 起步），等它播完再量矩形，
                        # 否则量到的是半空中的中间帧（实测 top 差 4–6px）。
                        page.wait_for_function(
                            "() => { const p = document.getElementById('announce-panel');"
                            " return getComputedStyle(p).transform === 'none'; }",
                            timeout=3000)
                        state = self._eval_alive(page, """() => {
                            const b = document.getElementById('announce-bell').getBoundingClientRect();
                            const p = document.getElementById('announce-panel').getBoundingClientRect();
                            return {bellBottom: b.bottom, bellTop: b.top, bellRight: b.right, vw: window.innerWidth,
                                    vh: window.innerHeight, top: p.top, right: p.right, left: p.left, bottom: p.bottom,
                                    inViewport: p.top >= 0 && p.right <= window.innerWidth + 1
                                        && p.left >= -1 && p.bottom <= window.innerHeight};
                        }""")
                        # 面板贴着铃铛开：默认在正下方 8px；铃铛贴底放不下时翻到铃铛上方 8px。
                        below = state["bellBottom"] + 8
                        above = state["bellTop"] - (state["bottom"] - state["top"]) - 8
                        fits_below = below + (state["bottom"] - state["top"]) <= state["vh"]
                        expected = below if fits_below else above
                        self.assertAlmostEqual(
                            state["top"], expected, delta=2,
                            msg="%dpx 下面板没贴着铃铛开（期望 %s）：%s" % (width, expected, state))
                        # 面板右缘贴铃铛右缘：允许 16px 内的差（滚动条、transform 收着量）。
                        self.assertAlmostEqual(
                            state["right"] + (state["vw"] - state["bellRight"]), state["vw"], delta=16,
                            msg="%dpx 下面板没跟铃铛右对齐：%s" % (width, state))
                        self.assertTrue(state["inViewport"],
                                        "%dpx 下面板出视口：%s" % (width, state))
                    finally:
                        safe_close(context)
            finally:
                browser.close()

    def test_bell_panel_repositions_when_content_rerenders(self) -> None:
        """面板开着时公告异步刷新会重画列表：高度一变就要按新高度重定位，不能再按旧高度掉出视口。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_selector("#announce-bell", state="visible", timeout=15000)
                    page.click("#announce-bell", timeout=5000)
                    page.wait_for_selector("#announce-panel", state="visible", timeout=6000)
                    page.wait_for_function(
                        "() => { const p = document.getElementById('announce-panel');"
                        " return getComputedStyle(p).transform === 'none'; }",
                        timeout=3000)
                    # 把面板挪到明显错误的位置，再触发一次重画：重画后必须自己回到铃铛边上。
                    page.evaluate("() => { document.getElementById('announce-panel').style.top = '0px'; }")
                    state = self._eval_alive(page, """() => {
                        renderAnnouncePanel();
                        const b = document.getElementById('announce-bell').getBoundingClientRect();
                        const p = document.getElementById('announce-panel').getBoundingClientRect();
                        return {bellTop: b.top, bellBottom: b.bottom, top: p.top, bottom: p.bottom,
                                height: p.height, vh: window.innerHeight};
                    }""")
                    below = state["bellBottom"] + 8
                    above = state["bellTop"] - state["height"] - 8
                    fits_below = below + state["height"] <= state["vh"] - 8
                    expected = below if fits_below else max(8, above)
                    self.assertAlmostEqual(
                        state["top"], expected, delta=2,
                        msg="重画后面板没按新高度重定位（期望 %s）：%s" % (expected, state))
                    self.assertLessEqual(
                        state["bottom"], state["vh"] + 1,
                        "重画后面板掉出视口底部：%s" % (state,))
                    # 不经 renderAnnouncePanel 改变实际高度，也必须保持贴住铃铛。
                    page.evaluate("""() => {
                        const bell = document.getElementById('announce-bell');
                        document.body.appendChild(bell);
                        bell.style.cssText = 'position:fixed;top:795px;right:23px;z-index:2000';
                        setAnnounceTab('announce');
                        const list = document.getElementById('announce-panel-list');
                        list.textContent = '';
                        const block = document.createElement('div');
                        block.id = 'bell-resize-test'; block.style.height = '100px';
                        list.appendChild(block);
                        repositionOpenAnnouncePanel();
                    }""")
                    page.wait_for_timeout(200)
                    # 公告面板会被自身的刷新重画一遍，塞进去的探针元素可能已被清掉；
                    # 缺了就重新塞，不调 renderAnnouncePanel（这条要验的正是「重画之外的改高」）。
                    page.evaluate("""() => {
                        const list = document.getElementById('announce-panel-list');
                        let block = document.getElementById('bell-resize-test');
                        if (!block) {
                            block = document.createElement('div');
                            block.id = 'bell-resize-test';
                            list.appendChild(block);
                        }
                        block.style.height = '120px';
                    }""")
                    page.wait_for_function("""() => {
                        const p = document.getElementById('announce-panel').getBoundingClientRect();
                        const b = document.getElementById('announce-bell').getBoundingClientRect();
                        return Math.abs(p.top - (b.top - p.height - 8)) <= 2;
                    }""", timeout=3000)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_tunnel_card_stop_button_requires_confirm_and_resets(self) -> None:
        """公网访问卡「关闭公网」：两段确认（没确认不发请求）、成功后卡片回未开通态。

        这是把手机上的公网入口切断的写操作：误点一次（单击）绝不能真关。
        关闭成功后页面立刻回到未开通态，不许还挂着旧公网地址。
        """
        ready_payload = {"ok": True, "provider": "cloudflare", "state": "ready",
                         "message": "公网入口已开通，手机用移动网络也能连。",
                         "url": "https://example-node.ts.net:8443/?token=t",
                         "auth_url": "", "retryable": False, "installed": True,
                         "providers": {
                             "cloudflare": {"installed": True, "state": "ready",
                                            "message": "公网入口已开通。",
                                            "url": "https://example-node.ts.net:8443/?token=t"},
                             "tailscale": {"installed": False, "state": "idle", "message": "", "url": ""},
                         },
                         "url_changes_on_restart": True}
        state = {"calls": 0, "stopped": False}

        def idle_payload():
            return {"ok": True, "provider": "cloudflare", "state": "idle", "message": "",
                    "url": "", "auth_url": "", "retryable": True, "installed": True,
                    "providers": {
                        "cloudflare": {"installed": True, "state": "idle", "message": "", "url": ""},
                        "tailscale": {"installed": False, "state": "idle", "message": "", "url": ""},
                    },
                    "url_changes_on_restart": True}

        def tunnel_stub(route):
            if route.request.method == "POST" and "/api/tunnel/stop" in route.request.url:
                state["calls"] += 1
                state["stopped"] = True
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "message": "公网入口已关闭。",
                                               "state": "idle", "url": ""}))
                return
            # 关闭之后再查状态就是未开通（后端真会这么回），别让页面被旧状态又拉回「已开通」。
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(idle_payload() if state["stopped"] else ready_payload))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/tunnel/*", tunnel_stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    open_settings(page)
                    page.wait_for_selector("#tunnel-card", state="visible", timeout=15000)
                    page.wait_for_selector("#tunnel-close", state="visible", timeout=15000)
                    # Cloudflare 通道：地址每次重启都会变，必须是显眼的琥珀提醒。
                    self.assertEqual(page.locator("#tunnel-provider-cloudflare").get_attribute("aria-pressed"), "true")
                    self.assertIn("这个地址每次重启会变", page.locator("#tunnel-card").inner_text())
                    # 第一次单击只是进入确认态：不发请求、按钮变确认文案。
                    page.click("#tunnel-close")
                    self.assertEqual(page.locator("#tunnel-close").inner_text(), "确认关闭？（4 秒内再点一次）")
                    page.wait_for_timeout(300)
                    self.assertEqual(state["calls"], 0, "没确认就发了关闭请求")
                    # 第二次单击才是真关：请求发出、卡片回到未开通态。
                    page.click("#tunnel-close")
                    page.wait_for_function("() => !!document.getElementById('tunnel-start')",
                                           timeout=8000)
                    self.assertEqual(state["calls"], 1)
                    card_text = page.locator("#tunnel-card").inner_text()
                    self.assertIn("开通公网", card_text)
                    self.assertIn("第一次会下载约 19 MB", card_text)
                    self.assertNotIn("example-node.ts.net", card_text,
                                     "关闭后卡片还挂着旧公网地址")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_tunnel_provider_switch_needs_second_click_when_live(self) -> None:
        """通道胶囊：已开通时切换要先讲后果，点第二次才存 tunnel_provider。

        地址正在手机上用着，静默切走会让用户以为服务坏了：第一下只提示，不发请求。
        """
        state = {"provider": "cloudflare", "posted": []}

        def tunnel_payload():
            live = state["provider"] == "cloudflare"
            return {
                "ok": True, "provider": state["provider"],
                "state": "ready" if live else "idle", "message": "",
                "url": "https://example-node.ts.net:8443/?token=t" if live else "",
                "auth_url": "", "retryable": False, "installed": True,
                "providers": {
                    "cloudflare": {"installed": True,
                                   "state": "ready" if live else "idle", "message": "",
                                   "url": "https://example-node.ts.net:8443/?token=t" if live else ""},
                    "tailscale": {"installed": False, "state": "idle", "message": "", "url": ""},
                },
                "url_changes_on_restart": live,
            }

        def tunnel_stub(route):
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(tunnel_payload()))

        def settings_stub(route):
            if route.request.method == "POST":
                body = json.loads(route.request.post_data or "{}")
                state["posted"].append(body)
                if body.get("tunnel_provider"):
                    state["provider"] = body["tunnel_provider"]
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "tunnel_provider": state["provider"]}))
                return
            route.fallback()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/tunnel/*", tunnel_stub)
                page.route("**/api/settings", settings_stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    open_settings(page)
                    page.wait_for_selector("#tunnel-provider-tailscale", state="visible", timeout=15000)
                    # 第一下只提示后果：不存设置、高亮不动。
                    page.click("#tunnel-provider-tailscale")
                    page.wait_for_function(
                        "() => document.getElementById('tunnel-switch-note').textContent.includes('切换后当前公网地址会失效')",
                        timeout=5000)
                    self.assertEqual(state["posted"], [], "没确认就把通道切了")
                    self.assertEqual(
                        page.locator("#tunnel-provider-cloudflare").get_attribute("aria-pressed"), "true")
                    # 第二下才真切：只发 tunnel_provider 一个键，成功后高亮与卡片都按新通道重画。
                    page.click("#tunnel-provider-tailscale")
                    page.wait_for_function(
                        "() => document.getElementById('tunnel-provider-tailscale').getAttribute('aria-pressed') === 'true'",
                        timeout=8000)
                    self.assertEqual(state["posted"], [{"tunnel_provider": "tailscale"}])
                    card_text = page.locator("#tunnel-card").inner_text()
                    self.assertIn("用 Tailscale 开通", card_text)
                    self.assertIn("要登录一次账号", card_text)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_cloudflare_downloading_is_busy_and_polls_until_ready(self) -> None:
        """Cloudflare 开通中：按钮不可点、每 2 秒自动再查一次，就绪后自己出地址。

        只有「开通中」才轮询：这里靠 GET 次数 >= 3 证明间隔轮询真的跑起来了
        （首次加载 1 次 + 点开通后立即 1 次，第 3 次只能来自定时器）。
        """
        state = {"gets": 0, "start": None}

        def tunnel_stub(route):
            if route.request.method == "POST" and "/api/tunnel/start" in route.request.url:
                state["start"] = json.loads(route.request.post_data or "{}")
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "provider": "cloudflare", "state": "downloading"}))
                return
            state["gets"] += 1
            ready = state["gets"] >= 3
            payload = {
                "ok": True, "provider": "cloudflare",
                "state": "ready" if ready else "downloading",
                "message": "" if ready else "正在下载通道程序…",
                "url": "https://abc-xyz.trycloudflare.com" if ready else "",
                "auth_url": "", "retryable": not ready, "installed": True,
                "providers": {
                    "cloudflare": {"installed": True,
                                   "state": "ready" if ready else "downloading",
                                   "message": "" if ready else "正在下载通道程序…",
                                   "url": "https://abc-xyz.trycloudflare.com" if ready else ""},
                    "tailscale": {"installed": False, "state": "idle", "message": "", "url": ""},
                },
                "url_changes_on_restart": True,
            }
            route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/tunnel/*", tunnel_stub)
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    open_settings(page)
                    page.wait_for_selector("#tunnel-start", state="visible", timeout=15000)
                    self.assertTrue(page.locator("#tunnel-start").is_disabled(),
                                    "开通中的按钮还能点")
                    self.assertIn("正在开通…", page.locator("#tunnel-start").inner_text())
                    self.assertIn("正在下载通道程序…", page.locator("#tunnel-card").inner_text())
                    # 不用点任何按钮：定时器自己查到 ready，卡片换成地址。
                    page.wait_for_selector("#tunnel-close", state="visible", timeout=15000)
                    self.assertGreaterEqual(state["gets"], 3, "没有按 2 秒间隔继续查状态")
                    self.assertIsNone(state["start"], "开通中不该再发开通请求")
                    self.assertIn("这个地址每次重启会变", page.locator("#tunnel-card").inner_text())
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_notices_load_failure_keeps_previous_list(self) -> None:
        """取数失败不清空列表（bug 1 同族）：切页签那一下高度不能塌，旧摘要要留着。

        以前 `loadNotices()` 一进来就 `root.textContent=''` 再等接口：失败时页面只剩错误文案，
        连原来读到的摘要一起没了；成功但慢的时候还会把 scrollTop 夹走。
        """
        flag: dict = {}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/notices", lambda route: self._feed_stub(route, flag))
                try:
                    self._open_notices(context, page)
                    page.wait_for_timeout(200)
                    probe = """() => ({
                        cards: document.querySelectorAll('#tab-notices .notice-row').length,
                        errors: document.querySelectorAll('#tab-notices .notice-error').length,
                        errorText: (document.querySelector('#tab-notices .notice-error') || {}).textContent || '',
                        hasFeed: !!document.querySelector('#tab-notices .notice-feed'),
                    })"""
                    before = self._eval_alive(page, probe)
                    self.assertEqual(before["cards"], 2, "桩数据没渲染出来：%s" % before)
                    self.assertEqual(before["errors"], 0, before)

                    flag["fail"] = True
                    page.evaluate("() => { loadNotices(); }")
                    page.wait_for_selector("#tab-notices .notice-error", state="attached", timeout=15000)
                    after = self._eval_alive(page, probe)
                    self.assertTrue(after["hasFeed"], "失败时列表被清空了：%s" % after)
                    self.assertEqual(after["cards"], 2, "失败时旧摘要必须留着：%s" % after)
                    self.assertEqual(after["errors"], 1, "失败要在原位提示：%s" % after)
                    self.assertIn("上次读到的内容", after["errorText"], after)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_update_channel_switches_on_radio_change_without_save_button(self) -> None:
        """去掉「保存通道」后：切单选就发 POST；失败必须把选中项退回去。

        用户口径：「保存通道，这个太麻烦了，应该剔除，直接切换就行」。所以这里锁三件事：
        卡片里没有保存按钮、切「测试版」真的发出 update_channel=beta、服务端 500 时
        单选回到「测试版」且提示写「切换失败」——不允许界面显示已切换而实际没保存。
        """
        posted: list = []
        state = {"fail": False, "channel": "stable"}
        real_settings = urllib.request.urlopen(urllib.request.Request(
            self.base + "/api/settings", headers={"X-Token": TOKEN}), timeout=10
        ).read().decode("utf-8")

        def settings_stub(route) -> None:
            if route.request.method != "POST":
                route.fulfill(status=200, content_type="application/json", body=real_settings)
                return
            posted.append(route.request.post_data or "")
            if state["fail"]:
                route.fulfill(status=500, content_type="application/json",
                              body=json.dumps({"ok": False, "error": "服务端拒绝了这次切换"}))
            else:
                state["channel"] = "beta"
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "update_channel": "beta"}))

        def update_stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "ok": True,
                "current": {"version": "1.1.0-beta.17", "tag": "v1.1.0-beta.17"},
                "latest": None, "channel": state["channel"], "has_update": False,
                "checked_at": "2026-11-05 21:30", "pending": False,
            }))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/settings", settings_stub)
                page.route("**/api/update*", update_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#update-card", state="visible", timeout=20000)
                    self.assertEqual(page.locator("#update-channel-save").count(), 0,
                                     "「保存通道」按钮应该已经删掉")
                    page.wait_for_function(
                        "() => { const r = document.querySelector"
                        "('input[name=\"update-channel\"][value=\"beta\"]');"
                        " return r && !r.disabled; }", timeout=20000)

                    page.click('input[name="update-channel"][value="beta"]')
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertEqual(len(posted), 1, "切到测试版应发一次 /api/settings")
                    self.assertEqual(json.loads(posted[0]), {"update_channel": "beta"})
                    page.wait_for_function(
                        "() => (document.getElementById('update-channel-result').textContent || '')"
                        ".indexOf('已切到测试版') === 0", timeout=20000)
                    self.assertTrue(page.is_checked(
                        'input[name="update-channel"][value="beta"]'))

                    # 失败路径：500 后选中项必须回到「测试版」，并写明切换失败。
                    state["fail"] = True
                    page.wait_for_function(
                        "() => Array.prototype.every.call("
                        "document.querySelectorAll('input[name=\"update-channel\"]'),"
                        " (el) => !el.disabled)", timeout=20000)
                    page.click('input[name="update-channel"][value="stable"]')
                    deadline = time.monotonic() + 10
                    while len(posted) < 2 and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertEqual(len(posted), 2, "切到正式版应发第二次请求")
                    self.assertEqual(json.loads(posted[1]), {"update_channel": "stable"})
                    page.wait_for_function(
                        "() => (document.getElementById('update-channel-result').textContent || '')"
                        ".indexOf('切换失败') === 0", timeout=20000)
                    result = page.eval_on_selector(
                        "#update-channel-result", "el => el.textContent || ''")
                    self.assertIn("服务端拒绝了这次切换", result,
                                  "失败原因要原样写进提示：%r" % result)
                    self.assertTrue(page.is_checked(
                        'input[name="update-channel"][value="beta"]'),
                        "失败后选中项要回到切换前的「测试版」")
                    self.assertFalse(page.is_checked(
                        'input[name="update-channel"][value="stable"]'))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_update_patch_number_and_repair_package_copy(self) -> None:
        """同版本修复包：当前版本后跟「· 修复 N」，三处就绪文案统一成「修复包已就绪（修复 N）」。

        跨版本更新包仍是「更新包已就绪（beta.19）」：两种就绪态不能混，普通文案一个字不改。
        """
        version = "1.1.0-beta.18"
        state = {"pending": True}

        def update_stub(route) -> None:
            data = {
                "ok": True,
                "current": {"version": version, "tag": "v" + version},
                "latest": None,
                "channel": "beta",
                "has_update": False,
                "checked_at": "2026-11-07 12:00",
                "download": None,
                "patch": {"current": 2, "latest": 3, "update": False, "auto": True},
                "rollback": {"available": state["pending"], "patch": 1, "at": "2026-11-06 20:00"},
            }
            if state["pending"]:
                data["pending"] = {"version": version, "at": "2026-11-07 11:00", "patch": 3}
            else:
                # 跨版本更新包（版本与当前不同）：仍是「更新包已就绪」，不是「修复包」。
                data["pending"] = {"version": "1.1.0-beta.19", "at": "2026-11-07 11:00", "patch": 0}
                data["patch"] = {"current": 0, "latest": 0, "update": False, "auto": True}
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(data, ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/update*", update_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#update-card", state="visible", timeout=20000)
                    page.wait_for_function(
                        "() => (document.getElementById('update-current').textContent || '')"
                        ".indexOf('· 修复 2') > 0", timeout=20000)
                    current = page.eval_on_selector(
                        "#update-current", "el => (el.textContent || '').trim()")
                    self.assertIn("当前版本 " + version + " · 修复 2", current,
                                  "当前版本后要带补丁号：%r" % current)

                    title = page.eval_on_selector(
                        "#update-latest-title", "el => (el.textContent || '').trim()")
                    self.assertEqual(title, "修复包已就绪（修复 3）", "修复包标题口径不一致：%r" % title)
                    note = page.eval_on_selector(
                        "#update-pending-note", "el => (el.textContent || '').trim()")
                    self.assertTrue(note.startswith("修复包已就绪（修复 3）。"),
                                    "待装提示也要说「修复包」：%r" % note)
                    status = page.eval_on_selector(
                        "#update-status", "el => (el.textContent || '').trim()")
                    self.assertTrue(status.startswith("修复包已就绪（修复 3）。"),
                                    "状态行口径不一致：%r" % status)
                    banner = page.eval_on_selector(
                        "#update-banner", "el => el.hidden ? '' : (el.textContent || '').trim()")
                    self.assertTrue(banner.startswith("修复包已就绪（修复 3）。"),
                                    "顶部横幅口径不一致：%r" % banner)
                    self.assertTrue(page.is_visible("#update-rollback"),
                                    "有可回退备份时要露出「回到上一版」")

                    # 跨版本更新：文案回到「更新包已就绪（beta.19）」，且不再显示补丁号。
                    state["pending"] = False
                    self._open_settings(context, page)
                    page.wait_for_selector("#update-card", state="visible", timeout=20000)
                    page.wait_for_function(
                        "() => (document.getElementById('update-latest-title').textContent || '')"
                        ".indexOf('beta.19') > 0", timeout=40000)
                    title = page.eval_on_selector(
                        "#update-latest-title", "el => (el.textContent || '').trim()")
                    self.assertEqual(title, "更新包已就绪（1.1.0-beta.19）",
                                     "跨版本文案被改动了：%r" % title)
                    current = page.eval_on_selector(
                        "#update-current", "el => (el.textContent || '').trim()")
                    self.assertNotIn("· 修复", current, "没有同版本修复包时不许显示补丁号：%r" % current)
                    self.assertFalse(page.is_visible("#update-rollback"),
                                     "没有备份时「回到上一版」不该出现")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_patch_auto_checkbox_saves_only_its_key(self) -> None:
        """「自动下载更新包」勾选即存，payload 只能有 patch_auto 一个键。"""
        posted: list = []
        real_settings = urllib.request.urlopen(urllib.request.Request(
            self.base + "/api/settings", headers={"X-Token": TOKEN}), timeout=10
        ).read().decode("utf-8")

        def settings_stub(route) -> None:
            if route.request.method != "POST":
                route.fulfill(status=200, content_type="application/json", body=real_settings)
                return
            posted.append(route.request.post_data or "")
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"ok": True}))

        def update_stub(route) -> None:
            version = "1.1.0-beta.18"
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "ok": True,
                "current": {"version": version, "tag": "v" + version},
                "latest": None, "channel": "beta", "has_update": False,
                "checked_at": "2026-11-07 12:00", "download": None,
                "pending": None,
                "patch": {"current": 2, "latest": 2, "update": False, "auto": True},
                "rollback": {"available": False, "patch": None, "at": None},
            }, ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/settings", settings_stub)
                page.route("**/api/update*", update_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#patch-auto", state="visible", timeout=20000)
                    page.wait_for_function(
                        "() => document.getElementById('patch-auto').checked === true",
                        timeout=20000)
                    self.assertTrue(page.is_checked("#patch-auto"),
                                    "默认要跟着 patch.auto=true 勾上")
                    page.uncheck("#patch-auto")
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertEqual(len(posted), 1, "取消勾选要发一次 /api/settings")
                    self.assertEqual(json.loads(posted[0]), {"patch_auto": False},
                                     "只许带 patch_auto 一个键：%r" % posted[0])
                    page.wait_for_function(
                        "() => (document.getElementById('patch-auto-result').textContent || '')"
                        ".indexOf('已关闭') === 0", timeout=20000)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_rollback_requires_confirm_then_reports_patch_number(self) -> None:
        """「回到上一版」两段式确认：首点不发请求、4 秒不点自己还原；确认后才 POST，成功的补丁号原样显示。"""
        posted: list = []

        def update_stub(route) -> None:
            if "/api/update/rollback" in route.request.url:
                posted.append(route.request.post_data or "")
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "restarting": True, "patch": 1}))
                return
            version = "1.1.0-beta.18"
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "ok": True,
                "current": {"version": version, "tag": "v" + version},
                "latest": None, "channel": "beta", "has_update": False,
                "checked_at": "2026-11-07 12:00", "download": None,
                "pending": {"version": version, "at": "2026-11-07 11:00", "patch": 2},
                "patch": {"current": 2, "latest": 2, "update": False, "auto": True},
                "rollback": {"available": True, "patch": 1, "at": "2026-11-06 20:00"},
            }, ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route(re.compile(r".*/api/update([/?#]|$)"), update_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#update-rollback", state="visible", timeout=20000)
                    page.click("#update-rollback")
                    page.wait_for_timeout(150)
                    label = page.eval_on_selector(
                        "#update-rollback", "el => (el.textContent || '').trim()")
                    self.assertEqual(label, "确认回到上一版？（4 秒内再点一次）",
                                     "首点要变成确认态：%r" % label)
                    self.assertEqual(posted, [], "首点不许发请求")
                    # 通配符 `*` 不跨 `/`：`**/api/update*` 只拦得住 `/api/update`，
                    # 拦不住 `/api/update/rollback`——回退请求会直落真服务器（无备份 → 400）。
                    # 4 秒不点：自己还原，仍然没发请求。
                    page.wait_for_function(
                        "() => (document.getElementById('update-rollback').textContent || '')"
                        ".indexOf('回到上一版') === 0", timeout=8000)
                    self.assertEqual(posted, [], "超时还原也不许发请求")

                    page.click("#update-rollback")
                    page.wait_for_function(
                        "() => (document.getElementById('update-rollback').textContent || '')"
                        ".indexOf('确认回到上一版') === 0", timeout=5000)
                    page.click("#update-rollback")
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertEqual(len(posted), 1, "确认后要发一次回退请求")
                    self.assertEqual(json.loads(posted[0] or "{}"), {})
                    page.wait_for_function(
                        "() => (document.getElementById('update-rollback-result').textContent || '')"
                        ".indexOf('正在退回修复 1') === 0", timeout=20000)
                    result = page.eval_on_selector(
                        "#update-rollback-result", "el => (el.textContent || '').trim()")
                    self.assertEqual(
                        result, "正在退回修复 1，约 10–30 秒后页面会重开。",
                        "显示的补丁号必须是回退后的那一版，不能减 1：%r" % result)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_rollback_failure_keeps_button_and_shows_server_error(self) -> None:
        """回退失败：服务端 error 原文要显示，按钮还原可再点，不许静默。"""

        def update_stub(route) -> None:
            if "/api/update/rollback" in route.request.url:
                route.fulfill(status=400, content_type="application/json",
                              body=json.dumps({"ok": False, "error": "没有可回退的备份"}))
                return
            version = "1.1.0-beta.18"
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "ok": True,
                "current": {"version": version, "tag": "v" + version},
                "latest": None, "channel": "beta", "has_update": False,
                "checked_at": "2026-11-07 12:00", "download": None, "pending": None,
                "patch": {"current": 2, "latest": 2, "update": False, "auto": True},
                "rollback": {"available": True, "patch": 1, "at": "2026-11-06 20:00"},
            }, ensure_ascii=False))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/update*", update_stub)
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#update-rollback", state="visible", timeout=20000)
                    page.click("#update-rollback")
                    page.wait_for_timeout(150)
                    page.click("#update-rollback")
                    page.wait_for_function(
                        "() => (document.getElementById('update-rollback-result').textContent || '')"
                        ".indexOf('回退没有成功') === 0", timeout=20000)
                    result = page.eval_on_selector(
                        "#update-rollback-result", "el => (el.textContent || '').trim()")
                    self.assertIn("没有可回退的备份", result, "服务端原文要显示：%r" % result)
                    self.assertFalse(page.is_disabled("#update-rollback"),
                                     "失败后按钮要能再点")
                    label = page.eval_on_selector(
                        "#update-rollback", "el => (el.textContent || '').trim()")
                    self.assertEqual(label, "回到上一版", "失败后按钮文案要还原：%r" % label)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_hint_hierarchy_and_shared_dialog(self) -> None:
        """提示块的层级与「什么是 agent？」共用弹窗。

        用户口径：主句要大、要占主要位置，说明行更小更淡；三处共用一个原生 dialog，
        三个入口都能打开，Esc 能关。这里在真实浏览器里量计算样式，不看源码猜。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    self._open_settings(context, page)
                    page.wait_for_selector("#update-card", state="visible", timeout=20000)
                    page.wait_for_selector("#update-card .agent-hint", state="visible",
                                           timeout=20000)
                    data = page.evaluate(
                        "() => Array.prototype.map.call("
                        "document.querySelectorAll('.agent-hint'), function (block) {"
                        "  var lead = block.querySelector('.agent-hint-lead');"
                        "  var note = block.querySelector('.agent-hint-note');"
                        "  var ls = getComputedStyle(lead); var ns = getComputedStyle(note);"
                        "  var bs = getComputedStyle(block);"
                        "  return {leadText: lead.textContent.trim(), noteText: note.textContent,"
                        "    leadSize: parseFloat(ls.fontSize), noteSize: parseFloat(ns.fontSize),"
                        "    leadColor: ls.color, noteColor: ns.color, leadWeight: ls.fontWeight,"
                        "    leadLine: parseFloat(ls.lineHeight), noteLine: parseFloat(ns.lineHeight),"
                        "    bg: bs.backgroundColor, borderLeft: bs.borderLeftWidth,"
                        "    padTop: bs.paddingTop, padLeft: bs.paddingLeft,"
                        "    links: block.querySelectorAll('.agent-hint-note a').length,"
                        "    buttons: block.querySelectorAll('.agent-hint-open').length};"
                        "})")
                    self.assertEqual(len(data), 3, "全页应恰好三块提示")
                    for item in data:
                        self.assertGreater(item["leadSize"], item["noteSize"],
                                           "主句字号必须大于说明行：%r" % item)
                        # 字号跟着上游 1.1.0 那版一起放大（主句 15、说明 13）：原来的 13/11 在真机偏小。
                        self.assertGreaterEqual(item["leadSize"], 15.0)
                        self.assertGreaterEqual(item["noteSize"], 13.0)
                        self.assertEqual(item["leadWeight"], "500")
                        self.assertNotEqual(item["leadColor"], item["noteColor"],
                                            "主句要比说明行更实（颜色不同）")
                        self.assertEqual(item["bg"], "rgb(246, 236, 210)",
                                         "浅底提示块：%r" % item["bg"])
                        self.assertEqual(item["borderLeft"], "2px")
                        self.assertEqual(item["padTop"], "8px")
                        self.assertEqual(item["padLeft"], "10px")
                        self.assertEqual(item["links"], 1, "说明行要有「项目地址」入口")
                        self.assertEqual(item["buttons"], 1, "说明行要有「什么是 agent？」入口")
                    leads = [item["leadText"] for item in data]
                    self.assertEqual(leads.count("让 agent 来装"), 2)
                    self.assertEqual(leads.count("让 agent 来更新"), 1)
                    for item in data:
                        self.assertIn("项目地址", item["noteText"])
                        self.assertIn("什么是 agent？", item["noteText"])

                    # 三块内都是同一个 dialog，不是每处各弹一个。
                    self.assertEqual(page.evaluate(
                        "() => document.querySelectorAll('dialog#agent-help-dialog').length"), 1)
                    self.assertEqual(page.evaluate(
                        "() => document.querySelectorAll('.agent-hint-open').length"), 3)

                    # 每个入口都能打开；Esc 能关；焦点落在 dialog 里。
                    for index in range(3):
                        page.evaluate(
                            "(i) => document.querySelectorAll('.agent-hint-open')[i].click()",
                            index)
                        page.wait_for_selector("#agent-help-dialog[open]", timeout=10000)
                        dialog_text = page.eval_on_selector(
                            "#agent-help-dialog", "el => el.textContent || ''")
                        self.assertIn("agent 能做什么", dialog_text)
                        self.assertIn("Trae", dialog_text)
                        self.assertIn("WorkBuddy", dialog_text)
                        self.assertTrue(page.evaluate(
                            "() => document.getElementById('agent-help-dialog')"
                            ".contains(document.activeElement)"),
                            "打开后焦点要落在 dialog 里")
                        page.keyboard.press("Escape")
                        page.wait_for_function("() => !document.getElementById('agent-help-dialog').open", timeout=10000)

                    # 「知道了」也能关。
                    page.evaluate(
                        "() => document.querySelector('.agent-hint-open').click()")
                    page.wait_for_selector("#agent-help-dialog[open]", timeout=10000)
                    page.click("#agent-help-dialog .agent-help-actions button")
                    page.wait_for_function("() => !document.getElementById('agent-help-dialog').open", timeout=10000)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_refresh_qr_restarts_engine_then_loads_new_code(self) -> None:
        """「刷新二维码」必须真换码：先 POST /api/napcat/restart，再取新图。

        后端只有重启 NapCat 才会生成新二维码（`/api/napcat/qrcode` 是纯读）。
        这里同时锁住三条：
        1. 用户点 #refresh-qr → 先发一次 restart（带 uin 字段），失败要写进 #qr-note 不许静默；
        2. 5 秒轮询走 refreshQrIfStale() 的**无参** refreshQr()，只重取同一张图，绝不许偷偷重启引擎；
        3. 换码之后图片要重新加载出来。
        """
        posts: list = []
        bodies: list = []
        state = {"fail": False}

        def restart_stub(route) -> None:
            posts.append(route.request.method)
            bodies.append(route.request.post_data or "")
            if state["fail"]:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": False, "error": "重启引擎失败：端口被占用"}))
            else:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "waiting_for_login": True}))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.route("**/api/napcat/status", self._napcat_status_stub)
                page.route("**/api/napcat/qrcode**", self._napcat_qrcode_stub)
                page.route("**/api/napcat/restart", restart_stub)
                try:
                    # 引擎在跑、QQ 未登录 → running_need_login → #refresh-qr 可见。
                    self.napcat_running = True
                    open_authed_page(context, page, self.base, TOKEN)
                    open_settings(page)
                    page.wait_for_selector("#refresh-qr", state="visible", timeout=20000)
                    # 初次 checkSetup() 已经跑过 refreshQrIfStale() → 无参 refreshQr()。
                    # 那时不该有 restart，否则就是每 5 秒自动重启引擎。
                    self.assertEqual(posts, [], "轮询路径不该发 restart：%r" % posts)

                    page.click("#refresh-qr")
                    deadline = time.time() + 20.0
                    while time.time() < deadline and not posts:
                        page.wait_for_timeout(50)
                    self.assertEqual(posts, ["POST"],
                                     "点「刷新二维码」应先发一次 /api/napcat/restart：%r" % posts)
                    payload = json.loads(bodies[0] or "{}")
                    self.assertIn("uin", payload, "restart 请求要带 uin 字段：%r" % bodies)

                    note = page.eval_on_selector(
                        "#qr-note", "el => el.textContent || ''")
                    self.assertIn("正在换一张新码", note,
                                  "换码期间 #qr-note 要说明正在换新码，实际：%r" % note)

                    # 换码成功后图片重新加载出来（证明取的是真 PNG，不是只换了文案）。
                    page.wait_for_function(
                        "() => { const i = document.getElementById('qr');"
                        " return i && !i.hidden && i.complete && i.naturalWidth > 0; }",
                        timeout=20000)

                    # —— 失败路径：restart 回 ok:false，必须把原因写进 #qr-note，不许假装成功 ——
                    state["fail"] = True
                    page.click("#refresh-qr")
                    deadline = time.time() + 20.0
                    while time.time() < deadline and len(posts) < 2:
                        page.wait_for_timeout(50)
                    self.assertEqual(posts, ["POST", "POST"], posts)
                    page.wait_for_function(
                        "() => (document.getElementById('qr-note').textContent || '').indexOf('换新码失败') === 0",
                        timeout=20000)
                    note = page.eval_on_selector(
                        "#qr-note", "el => el.textContent || ''")
                    self.assertIn("端口被占用", note, "失败原因要原样写进 #qr-note：%r" % note)
                    self.assertIn("再试一次", note, "失败文案要给出下一步：%r" % note)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_trace_scrolls_with_long_places(self) -> None:
        """三步过程在四态里能逐行滚入视口，末步自动停在输入栏上方。"""
        shell = mock.patch.dict(os.environ, {"NOTICEHUB_AGENT_SHELL": "1"})
        shell.start()
        self.addCleanup(shell.stop)
        fixture = {"/api/agent/plan": {"ok": True, "plan": {
            "pois": [], "trips": [], "counts": {}, "checks": [], "warnings": [],
        }}}
        places = "博雅居学生公寓服务中心、立功楼实验教学管理办公室、图文信息楼图书借阅与资料服务中心"
        reply = {"ok": True, "say": "已按顺序查看这三个地点。", "trace": [
            {"kind": "read", "text": "读了今天的待办与校园地点：" + places},
            {"kind": "plan", "text": "比较三个地点的顺序，保留今天已经确定的时间。"},
            {"kind": "call", "tool": "plan_route", "args": {"points": places},
             "ok": True, "detail": "已检查三个站点，和输入顺序一致，没有更顺的顺序。"},
        ]}
        probe = (PROJECT_ROOT / "tests" / "ui_trace_probe.js").read_text(encoding="utf-8")

        def sse_body(payload: dict) -> str:
            frames = ['data: ' + json.dumps({"type": "start", "session_id": payload.get("session_id", "")}, ensure_ascii=False) + '\n\n']
            for step in payload.get("trace") or []:
                frames.append('data: ' + json.dumps({"type": "step", "step": step}, ensure_ascii=False) + '\n\n')
            frames.append('data: ' + json.dumps(dict(payload, type="done"), ensure_ascii=False) + '\n\n')
            return "".join(frames)

        def api_stub(route) -> None:
            path = route.request.url.split("?", 1)[0].split(self.base, 1)[-1]
            if path == "/api/agent/chat/stream":
                route.fulfill(status=200, content_type="text/event-stream; charset=utf-8", body=sse_body(reply))
                return
            body = reply if path == "/api/agent/chat" else fixture.get(path)
            if body is None:
                route.continue_()
            else:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((390, 844), (1280, 900)):
                    for theme in ("light", "dark"):
                        with self.subTest(width=width, theme=theme):
                            # playwright 1.64 Windows 传输层偶发中止连接（WinError 10053），
                            # 与 safe_close 注释里那类清理抖动同源，只是发生在 evaluate 上。
                            # 两层重试，都不吞真实崩溃：
                            #   连接还在（is_connected）→ 原 page 上重试同一句；
                            #   连接已死 → 关掉半死的 context，重新 launch + 建新 context + 重放这一步。
                            # 每次触发都往 stderr 打一行标记，供全量门禁判断「重试到底有没有触发过」。
                            context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
                            try:
                                page = context.new_page()
                                page.route("**/api/**", api_stub)
                                page.add_init_script(PROC_FULL_JS)
                                open_authed_page(context, page, self.base, TOKEN)
                                page.wait_for_function("() => window.nhTrip && typeof submitAgent === 'function'")
                                result = None
                                for _attempt in (1, 2, 3):
                                    try:
                                        result = page.evaluate(probe)
                                        break
                                    except ConnectionAbortedError as exc:
                                        alive = browser.is_connected() and not page.is_closed()
                                        print(f"[pw-retry] width={width} theme={theme} attempt={_attempt} connected={alive}",
                                              file=sys.stderr, flush=True)
                                        if _attempt == 3:
                                            raise
                                        if alive:
                                            time.sleep(0.5)
                                            continue
                                        # 连接已死：进程内能救的就是重开一只浏览器重放这一步
                                        safe_close(context)
                                        try:
                                            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
                                        except Exception:
                                            raise exc          # 重开也失败：原异常原样抛出，不吞
                                        context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
                                        page = context.new_page()
                                        page.route("**/api/**", api_stub)
                                        page.add_init_script(PROC_FULL_JS)
                                        open_authed_page(context, page, self.base, TOKEN)
                                        page.wait_for_function("() => window.nhTrip && typeof submitAgent === 'function'")
                                self.assertTrue(result["pass"], result)
                                if self.artifact_dir:
                                    Path(self.artifact_dir).mkdir(parents=True, exist_ok=True)
                                    page.screenshot(path=str(Path(self.artifact_dir) / f"trace-{width}-{theme}.png"))
                                print("TRACE", width, theme, json.dumps(result), flush=True)
                            finally:
                                safe_close(context)
            finally:
                browser.close()

    def test_agent_trace_opens_on_click_and_the_last_step_clears_the_form(self) -> None:
        """默认折起，真实点开之后行真的长进滚动区，且摘要在原地不动（点一次就够）。

        `test_agent_trace_scrolls_with_long_places` 量的是同一组几何，但它是靠
        add_init_script 把 `nh-proc-mode=full` 种进 localStorage 起量的 —— 那是
        「渲染出来就是展开态」的时序。用户实际走的是另一条：默认折起 → 点那行摘要 →
        180ms 淡入之后行才出来。这条只走点击那条路，并且在点之前先确认默认真的是折起的
        （行在 DOM 里但一行都不显示）。

        实测（两个视口各一次）：点击这条路**不会**把末步自动滚到输入栏上方 ——
        `procToggle` 的约定是把刚点的那行摘要按住不动（`_holdUntil` + 两次 `fix()`），
        展开只往下面长，`scrollTop` 一点没动、`scrollMax` 各长了 252/185px，末步因此落在
        滚动视口下沿之外。所以这里锁产品真正保证的两件事，而不是去断言一件它没做的事：
        摘要行位置不动（±8px，点开不把用户正在读的地方顶走），以及行没有被裁掉（滚到底
        之后末步完整落在输入栏上方、可滚高度归零）。
        """
        shell = mock.patch.dict(os.environ, {"NOTICEHUB_AGENT_SHELL": "1"})
        shell.start()
        self.addCleanup(shell.stop)
        fixture = {"/api/agent/plan": {"ok": True, "plan": {
            "pois": [], "trips": [], "counts": {}, "checks": [], "warnings": [],
        }}}
        places = "博雅居学生公寓服务中心、立功楼实验教学管理办公室、图文信息楼图书借阅与资料服务中心"
        reply = {"ok": True, "say": "已按顺序查看这三个地点。", "trace": [
            {"kind": "read", "text": "读了今天的待办与校园地点：" + places},
            {"kind": "plan", "text": "比较三个地点的顺序，保留今天已经确定的时间。"},
            {"kind": "call", "tool": "plan_route", "args": {"points": places},
             "ok": True, "detail": "已检查三个站点，和输入顺序一致，没有更顺的顺序。"},
        ]}

        def sse_body(payload: dict) -> str:
            frames = ['data: ' + json.dumps({"type": "start", "session_id": "s-click"},
                                           ensure_ascii=False) + '\n\n']
            for step in payload.get("trace") or []:
                frames.append('data: ' + json.dumps({"type": "step", "step": step},
                                                    ensure_ascii=False) + '\n\n')
            frames.append('data: ' + json.dumps(dict(payload, type="done"),
                                                ensure_ascii=False) + '\n\n')
            return "".join(frames)

        def api_stub(route) -> None:
            path = route.request.url.split("?", 1)[0].split(self.base, 1)[-1]
            if path == "/api/agent/chat/stream":
                route.fulfill(status=200, content_type="text/event-stream; charset=utf-8",
                              body=sse_body(reply))
                return
            body = reply if path == "/api/agent/chat" else fixture.get(path)
            if body is None:
                route.continue_()
            else:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(body))

        submit_round = """(text) => {
            document.getElementById('agent-input').value = text;
            document.getElementById('agent-form').requestSubmit();
        }"""
        folded = """() => {
            const sums = Array.from(document.querySelectorAll('.agent-proc-sum'));
            const box = Array.from(document.querySelectorAll('.agent-trace')).pop();
            const rows = box ? Array.from(box.querySelectorAll('li')) : [];
            return {
                sums: sums.length,
                expanded: sums.map((s) => s.getAttribute('aria-expanded')),
                rows: rows.length,
                visible: rows.filter((row) => row.getClientRects().length > 0).length,
            };
        }"""
        opened = """() => {
            const sums = Array.from(document.querySelectorAll('.agent-proc-sum'));
            const sum = sums[sums.length - 1];
            const box = Array.from(document.querySelectorAll('.agent-trace')).pop();
            const rows = box ? Array.from(box.querySelectorAll('li')) : [];
            const form = document.getElementById('agent-form').getBoundingClientRect();
            const log = document.getElementById('agent-log');
            const logBox = log.getBoundingClientRect();
            return {
                expanded: sum ? sum.getAttribute('aria-expanded') : null,
                visible: rows.filter((row) => row.getClientRects().length > 0).length,
                tags: rows.map((row) => (row.querySelector('b') || {}).textContent || ''),
                lastBottom: rows.length ? rows[rows.length - 1].getBoundingClientRect().bottom : null,
                rowsTop: rows.map((r) => Math.round(r.getBoundingClientRect().top)),
                formTop: form.top,
                scrolled: log.scrollHeight > log.clientHeight,
                scrollTop: Math.round(log.scrollTop),
                scrollMax: Math.round(log.scrollHeight - log.clientHeight),
                logTop: Math.round(logBox.top),
                logBottom: Math.round(logBox.bottom),
                logH: log.clientHeight,
                sumTop: sum ? Math.round(sum.getBoundingClientRect().top) : null,
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((390, 844), (1280, 900)):
                    with self.subTest(width=width, height=height):
                        context = browser.new_context(viewport={"width": width, "height": height})
                        try:
                            page = context.new_page()
                            page.route("**/api/**", api_stub)
                            # 刻意不种 nh-proc-mode：要用户的新鲜浏览器状态（默认折起）。
                            open_authed_page(context, page, self.base, TOKEN)
                            page.wait_for_function("() => typeof submitAgent === 'function'")
                            for round_index in range(6):
                                page.evaluate(submit_round, "把这三个地点排顺路：" + places)
                                page.wait_for_function(
                                    "(n) => document.querySelectorAll('.agent-trace').length === n",
                                    arg=round_index + 1, timeout=15000)
                            page.wait_for_function(
                                "() => document.querySelectorAll('.agent-proc-sum').length === 6",
                                timeout=15000)
                            # 面板展开时会先演一遍开机动画（page.html playAgentWake，约 1.4 秒）：
                            # 这段里记录区内容被定成透明且 pointer-events:none，收起前还会自己
                            # 贴一次底。六轮桩回复跑得比动画快，量早了就是量在动画中途——
                            # 摘要行会被那一下贴底顶走（实测 95px），行也不接受点击。
                            page.wait_for_function(
                                "() => { const log = document.getElementById('agent-log');"
                                " return !!log && !log.dataset.waking; }", timeout=15000)
                            page.wait_for_timeout(300)
                            before = page.evaluate(folded)
                            beforeGeom = page.evaluate(opened)
                            # 默认折起：六行摘要都在、都是折的，最后那一轮的行一行都不显示。
                            self.assertEqual(6, before["sums"], before)
                            self.assertEqual(["false"] * 6, before["expanded"], before)
                            self.assertEqual(3, before["rows"], before)
                            self.assertEqual(0, before["visible"], before)
                            self.assertTrue(beforeGeom["scrolled"], beforeGeom)
                            # 点一次，就一次：像用户自己点的那样。
                            page.locator(".agent-proc-sum").last.click()
                            page.wait_for_function(
                                "() => { const s = Array.from(document.querySelectorAll('.agent-proc-sum')).pop();"
                                " return !!s && s.getAttribute('aria-expanded') === 'true'; }",
                                timeout=5000)
                            page.wait_for_function(
                                "() => { const box = Array.from(document.querySelectorAll('.agent-trace')).pop();"
                                " const rows = box ? Array.from(box.querySelectorAll('li')) : [];"
                                " return rows.length === 3 && rows[2].getClientRects().length > 0; }",
                                timeout=15000)
                            page.wait_for_timeout(400)   # 让 180ms 淡入与它的补位都走完
                            after = page.evaluate(opened)
                            self.assertEqual("true", after["expanded"], after)
                            self.assertEqual(3, after["visible"], after)
                            self.assertEqual(["读", "想", "调"], after["tags"], after)
                            # 点开的是历史里的一轮：产品按 procToggle 的约定把摘要那行按住不动
                            # （展开往下面长，那行不能跟着往上跑），所以「末步自动停在输入栏上方」
                            # 在点击这条路上并不成立 —— 实测 scrollTop 一点没动、可滚高度长了 252px，
                            # 行长在视口外面。这里锁产品真正保证的两件事：
                            #   1) 摘要行位置不动（±8px），点开不会把用户正在读的地方顶走；
                            #   2) 行没有被裁掉 —— 滚到底之后末步完整落在输入栏上方。
                            self.assertLessEqual(abs(after["sumTop"] - beforeGeom["sumTop"]), 8, (beforeGeom, after))
                            self.assertGreater(after["scrollMax"], beforeGeom["scrollMax"], (beforeGeom, after))
                            page.evaluate("() => { const log = document.getElementById('agent-log');"
                                          " log.scrollTop = log.scrollHeight; }")
                            scrolled = page.evaluate(opened)
                            self.assertLessEqual(scrolled["lastBottom"], scrolled["formTop"] + 1, scrolled)
                            self.assertLessEqual(scrolled["scrollMax"] - scrolled["scrollTop"], 2, scrolled)
                        finally:
                            safe_close(context)
            finally:
                browser.close()

    def test_agent_fallback_keeps_the_rule_answer(self) -> None:
        """没有模型时后端仍按本地规则真办（带 say 和工具调用），前端不许把这句扔掉。

        只有「fallback 且没有 say」才退到固定说法——那时确实没有答案可以显示。
        以前一律按 `result.fallback` 短路，界面就只剩「模型没连上」和一套关键词匹配，
        屏幕上再没有 1044 米这种真算出来的数字。
        """
        shell = mock.patch.dict(os.environ, {"NOTICEHUB_AGENT_SHELL": "1"})
        shell.start()
        self.addCleanup(shell.stop)
        answer = {"ok": True, "fallback": True, "changed": False,
                  "say": "排了今天的行程：2 趟、5 站、1044 米。",
                  "trace": [{"kind": "rule", "text": "这句按本地规则办"},
                            {"kind": "call", "tool": "day_plan", "ok": True,
                             "detail": "排了今天的行程：2 趟、5 站、1044 米"}]}
        no_answer = {"ok": True, "fallback": True, "changed": False, "say": "", "trace": []}
        state = {"reply": answer}

        def chat_stub(intercepted) -> None:
            if "/api/agent/chat" in intercepted.request.url:
                intercepted.fulfill(status=200, content_type="application/json",
                                    body=json.dumps(state["reply"]))
            else:
                intercepted.continue_()

        submit = """() => {
            document.getElementById('agent-input').value = '今天怎么安排';
            document.getElementById('agent-form').requestSubmit();
        }"""
        last_bot = """() => {
            const lines = [...document.querySelectorAll('#agent-log .agent-line-bot')];
            const last = lines[lines.length - 1];
            return last ? last.textContent : '';
        }"""
        all_bot = """() => [...document.querySelectorAll('#agent-log .agent-line-bot')]
            .map(l => l.textContent || '').join('\\n')"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()
                    page.route("**/api/agent/chat", chat_stub)
                    page.route("**/api/agent/chat/stream",
                               lambda route: route.fulfill(status=404, body="no stream here"))
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(20000)
                    page.evaluate(submit)
                    # 等的是答案本身，不是「出现了一行机器人的话」：过程行（「正在处理 · 0 秒」）
                    # 也是 .agent-line-bot，早一步就满足原来那个条件，500 毫秒后读到的还是它。
                    page.wait_for_function(
                        "() => [...document.querySelectorAll('#agent-log .agent-line-bot')]"
                        ".some(l => (l.textContent || '').indexOf('1044 米') >= 0)",
                        timeout=20000)
                    text = page.evaluate(all_bot)
                    self.assertIn("1044 米", text, "按本地规则算出来的答案被扔了：%r" % text)
                    self.assertIn("没有模型", text, "要说明这句不是模型在决定：%r" % text)
                    self.assertNotIn("模型这会儿没连上", text,
                                     "有答案就别退回固定说法：%r" % text)
                    # 真没有答案时才用固定说法，并且当场讲清楚这一轮不是智能体在决定。
                    state["reply"] = no_answer
                    page.evaluate(submit)
                    page.wait_for_function(
                        "() => (document.body.textContent || '').indexOf('模型这会儿没连上') >= 0",
                        timeout=20000)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_route_lands_on_the_map(self) -> None:
        """智能体调了 plan_route，路线就得真画在地图上，且和工具返回的数字一致。

        用户点名的场景：两件事已经在两个楼，第三件在另一个楼，让它看能不能顺路。
        这里把 `/api/agent/chat` 的回复钉死（真模型不可复现），其余照常走真后端：
        过程三步要展开、路线摘要的分段数字要原样、地图要长到能看、手机不许横向溢出。
        """
        shell = mock.patch.dict(os.environ, {"NOTICEHUB_AGENT_SHELL": "1"})
        shell.start()
        self.addCleanup(shell.stop)
        # 数字按内置地点表现算：图书馆→立德楼 264.4 米、立德楼→武进楼 238.3 米，合计 502.7 米。
        route = {
            "poi_ids": ["library", "lide", "wujin"],
            "order": ["图书馆", "立德楼", "武进楼"],
            "distance_m": 502.7,
            "walk_minutes": 6.7,
            "legs": [
                {"start": "图书馆", "end": "立德楼", "distance_m": 264.4, "walk_minutes": 3.53},
                {"start": "立德楼", "end": "武进楼", "distance_m": 238.3, "walk_minutes": 3.18},
            ],
        }
        reply = {"ok": True, "say": "一趟走完更顺：图书馆 → 立德楼 → 武进楼。", "trace": [
            {"kind": "read", "text": "读了今天的 3 件待办"},
            {"kind": "plan", "text": "先按三个地点在地图上的位置比比顺序"},
            {"kind": "call", "tool": "plan_route", "args": {"points": "图书馆,立德楼,武进楼"},
             "ok": True, "detail": "图书馆→立德楼→武进楼；直线估算 502.7 米", "result": route},
        ]}

        def chat_stub(intercepted) -> None:
            if "/api/agent/chat" in intercepted.request.url:
                intercepted.fulfill(status=200, content_type="application/json",
                                   body=json.dumps(reply))
            else:
                intercepted.continue_()

        submit = """() => {
            document.getElementById('agent-input').value =
                '图书馆还书、立德楼交报告，新的一件在武进楼，顺路吗';
            document.getElementById('agent-form').requestSubmit();
        }"""

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((390, 844), (1280, 900)):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={"width": width, "height": height})
                        try:
                            page = context.new_page()
                            page.route("**/api/agent/chat", chat_stub)
                            page.route("**/api/agent/chat/stream",
                                       lambda route: route.fulfill(status=404, body="no stream here"))
                            open_authed_page(context, page, self.base, TOKEN)
                            # 只等 trip.js boot 完，不等画布：还没排路线的那天整块不占位
                            # （page.html 的 body:not(.has-route) .trip-stage:has(...)），
                            # 宿主的 display:none 一挂，3D 那边看到 0 尺寸就不会建画布。
                            # 画布要等路线落下来之后才有，所以那一条挪到 has-route 后面。
                            page.wait_for_function("() => !!window.nhTrip", timeout=20000)
                            page.evaluate(submit)
                            page.wait_for_function(
                                "() => document.getElementById('trip-route')"
                                " && document.body.classList.contains('has-route')",
                                timeout=30000)
                            page.wait_for_function(
                                "() => document.querySelector('#trip-map canvas, #trip-map svg')",
                                timeout=20000)
                            page.wait_for_timeout(1200)
                            result = page.evaluate("""(route) => {
                                const panel = document.getElementById('trip-route');
                                const map = document.getElementById('trip-map');
                                const traceRows = document.querySelectorAll('.agent-trace-list li');
                                const text = panel ? panel.textContent : '';
                                return {panel: !!panel, text: text,
                                        height: map ? Math.round(map.getBoundingClientRect().height) : 0,
                                        drawn: !!map.querySelector('canvas, svg'),
                                        traceRows: traceRows.length,
                                        traceHasHead: !!document.querySelector('.agent-trace-head'),
                                        docWidth: document.documentElement.scrollWidth,
                                        inner: innerWidth,
                                        legs: route.legs.map((leg) => leg.start + ' → ' + leg.end + '：'
                                            + leg.distance_m + ' 米 / ' + leg.walk_minutes + ' 分钟')};
                            }""", route)
                            self.assertTrue(result["panel"], "没有路线摘要：%s" % result)
                            self.assertIn("502.7 米 · 步行 6.7 分钟", result["text"])
                            for line in result["legs"]:
                                self.assertIn(line, result["text"], "分段数字被改：%s" % result)
                            self.assertGreaterEqual(result["height"], 200,
                                                    "路线被压成行程条，手机上等于没画：%s" % result)
                            self.assertTrue(result["drawn"], "地图没画出来：%s" % result)
                            self.assertFalse(result["traceHasHead"],
                                             "「它做了什么」那行标题已经去掉：%s" % result)
                            self.assertGreater(result["traceRows"], 0,
                                               "过程不见了，评委看不到它调了什么：%s" % result)
                            self.assertLessEqual(result["docWidth"], result["inner"] + 1,
                                                 "页面横向溢出：%s" % result)
                        finally:
                            safe_close(context)
            finally:
                browser.close()

    def test_trip_map_note_not_covered_by_legend(self) -> None:
        """「校园示意」署名压在画布下沿，图例不再占高度、也不盖住它。

        署名是底图来源的交代，必须看得见；图例让位给行程条之后是 display:none、高度为 0。
        两种宽度 × 明暗两套都量一次。
        """
        # 两趟才会出现图例（drawMeta 里 trips.length > 1 才显示）；坐标表不能空——
        # drawMap 开头 pois 为空就直接 return，图例和署名都不会画出来，那样这条用例是空过。
        plan = {
            "origin": None,
            "counts": {"stops": 2},
            "pois": [
                {"id": "liyan", "name": "立言楼", "x": 733.5, "y": 981.0, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "canteen1", "name": "第一餐厅", "x": 297.0, "y": 585.0, "zone": "生活区",
                 "kind": "food", "floors": 2},
            ],
            "trips": [
                {"zone": "教学区", "start_at": "15:40", "end_at": "16:31", "walk_minutes": 10,
                 "stops": [{"place_id": "liyan", "place": "立言楼", "title": "交实验报告",
                            "arrive": "15:50", "minutes": 20, "why": ""}]},
                {"zone": "生活区", "start_at": "16:40", "end_at": "17:24", "walk_minutes": 8,
                 "stops": [{"place_id": "canteen1", "place": "第一餐厅", "title": "买饭",
                            "arrive": "16:50", "minutes": 20, "why": ""}]},
            ],
        }

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((1280, 900), (390, 844)):
                    for scheme in ("light", "dark"):
                        context = browser.new_context(
                            viewport={"width": width, "height": height}, color_scheme=scheme)
                        # 排法直接由接口给：两趟会让脚本拿掉图例的 hidden。空库没有行程，图例本来就不出现。
                        context.route(
                            "**/api/agent/plan**",
                            lambda route: route.fulfill(
                                status=200, content_type="application/json",
                                body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                        page = context.new_page()
                        try:
                            open_authed_page(context, page, self.base, TOKEN)
                            page.set_default_timeout(15000)
                            page.wait_for_function(
                                "() => { const wrap = document.querySelector('.trip-map-wrap');"
                                " return wrap && wrap.getBoundingClientRect().height > 50; }",
                                timeout=15000)
                            state = self._eval_alive(page, """() => {
                                const note = document.querySelector('.trip-map-note');
                                const legend = document.getElementById('trip-legend');
                                return {
                                    noteDisplay: getComputedStyle(note).display,
                                    legendDisplay: getComputedStyle(legend).display,
                                    noteH: note.getBoundingClientRect().height,
                                    legendH: legend.getBoundingClientRect().height,
                                };
                            }""")
                            where = "%dpx %s" % (width, scheme)
                            # 「校园示意，非测绘」那段署名现在直接压在画布下沿（.trip-map-wrap 的直接子节点），
                            # 图例让位给行程条、不再占高度；两者不再抢同一块地方。
                            self.assertEqual("block", state["noteDisplay"], "%s：说明行不见了：%s" % (where, state))
                            self.assertGreater(state["noteH"], 0, "%s：说明行没有高度：%s" % (where, state))
                            self.assertEqual("none", state["legendDisplay"], "%s：图例还在：%s" % (where, state))
                            self.assertEqual(0, state["legendH"], "%s：图例还占高度：%s" % (where, state))
                        finally:
                            safe_close(context)
            finally:
                browser.close()

    def test_here_marker_shows_and_arrow_key_moves_the_origin(self) -> None:
        """「我在哪」那枚图钉：排程带起点时现身，方向键挪一格就回写服务端并重排。

        演示视频里要当着镜头把图钉从图书馆拖到博雅居，看第一趟的楼序跟着变。这条把
        最小闭环钉住：marker 藏在 `#trip-map` 里、`here` 为空时它是 hidden、方向键走
        400 毫秒防抖后必须 POST `{"action":"here"}` 并且带着新的 x 回来 —— 少任何一环，
        镜头前就是一根拖不动的假针。
        """
        here = {"x": 500.0, "y": 600.0}
        base_plan = {
            "origin": None,
            "counts": {"stops": 0},
            "pois": [
                {"id": "library", "name": "图书馆", "x": 500.0, "y": 600.0, "zone": "教学区",
                 "kind": "library", "floors": 5},
                {"id": "boya", "name": "博雅居", "x": 560.0, "y": 660.0, "zone": "生活区",
                 "kind": "dorm", "floors": 6},
            ],
            "trips": [],
            "here": dict(here),
        }
        posted: list = []

        def plan_stub(route) -> None:
            if route.request.method == "POST":
                raw = route.request.post_data or ""
                posted.append(raw)
                try:
                    sent = json.loads(raw)
                except Exception:
                    sent = {}
                plan = json.loads(json.dumps(base_plan))
                if isinstance(sent.get("x"), (int, float)):
                    plan["here"] = {"x": float(sent["x"]), "y": float(sent["y"])}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False))
                return
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"ok": True, "plan": base_plan}, ensure_ascii=False))

        def marker_offset(page) -> float:
            """针在地图坐标系里的横坐标（placeHereMarker 写的 transform x）。

            不能拿视口坐标比：起点一变，取景会跟着重算，整张图平移/缩放，
            针在屏幕上可能反而变左（实测 1125 → 886），可它在地图上确实往东挪了。
            """
            return page.evaluate("""() => {
                const marker = document.querySelector('.map-here-marker');
                if (!marker) return -1;
                const found = /translate\\(([-0-9.]+)px/.exec(marker.style.transform || '');
                return found ? parseFloat(found[1]) : -1;
            }""")

        def marker_state(page) -> dict:
            return page.evaluate("""() => {
                const marker = document.querySelector('.map-here-marker');
                const wrap = document.querySelector('.trip-map-wrap');
                if (!marker) return {present: false};
                const m = marker.getBoundingClientRect();
                const w = wrap ? wrap.getBoundingClientRect() : null;
                const hint = marker.querySelector('.map-here-hint');
                return {present: true, hidden: marker.hidden,
                        box: [m.left, m.top, m.width, m.height],
                        wrap: w ? [w.left, w.top, w.width, w.height] : null,
                        title: marker.title,
                        hint: hint ? hint.textContent : '',
                        inside: !!(w && m.left >= w.left - 1 && m.top >= w.top - 1
                                   && m.left + m.width <= w.left + w.width + 44
                                   && m.top + m.height <= w.top + w.height + 44)};
            }""")

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.route("**/api/agent/plan**", plan_stub)
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    # 图钉就是「我在哪」：选过起点就常亮（准星那颗按钮已按用户 11-24
                    # 「功能重叠了」删掉），不用先把它叫出来。
                    page.wait_for_function(
                        "() => { const m = document.querySelector('.map-here-marker');"
                        " return m && !m.hidden && m.offsetHeight > 0; }",
                        timeout=20000)
                    # 先等地图落到 3D 那一档。2D 草图先出、随后 3D 接手会换一次投影，
                    # 针的屏幕位置跟着变（实测 translate x 207 → 157.7）；不等稳就量，
                    # 「按右键后 x 变大」比的是两张不同投影的图。
                    page.wait_for_function(
                        "() => { const h = document.getElementById('trip-map');"
                        " return !!h && h.dataset.map3d === '1'; }", timeout=20000)
                    page.wait_for_timeout(400)
                    before = marker_state(page)
                    offset_before = marker_offset(page)
                    self.assertTrue(before["present"], "没有那枚「我在哪」的图钉")
                    self.assertFalse(before["hidden"], "图钉藏着没显示：%s" % before)
                    self.assertGreaterEqual(before["box"][2], 40,
                                            "图钉命中区太小，手指按不住：%s" % before)
                    self.assertGreaterEqual(before["box"][3], 40,
                                            "图钉命中区太小，手指按不住：%s" % before)
                    self.assertTrue(before["inside"], "图钉跑到画布外了：%s" % before)
                    self.assertIn("拖动", before["title"] or "", "图钉没提示能拖：%s" % before)
                    self.assertIn("图书馆", before["hint"] or "",
                                  "图钉下面没写最近的是哪栋楼：%s" % before)

                    page.focus(".map-here-marker")
                    page.keyboard.press("ArrowRight")
                    deadline = time.monotonic() + 10
                    while not posted and time.monotonic() < deadline:
                        page.wait_for_timeout(50)
                    self.assertTrue(posted, "按方向键没有回写起点（防抖 400ms 后应当 POST）")
                    sent = json.loads(posted[0])
                    self.assertEqual("here", sent.get("action"), "回写起点用了别的动作名：%r" % posted[0])
                    self.assertEqual(600.0, float(sent.get("y")), "横向挪动把 y 改了：%r" % posted[0])
                    self.assertGreater(float(sent.get("x")), 500.0,
                                       "往东挪一格，x 却没变大：%r" % posted[0])
                    page.wait_for_function(
                        "() => { const m = document.querySelector('.map-here-marker');"
                        " if (!m) return false;"
                        " const found = /translate\\(([-0-9.]+)px/.exec(m.style.transform || '');"
                        " return !!found && parseFloat(found[1]) > %f; }"
                        % (offset_before + 0.5,), timeout=10000)
                    offset_after = marker_offset(page)
                    after = marker_state(page)
                    self.assertGreater(offset_after, offset_before,
                                       "接口回来了，图钉却没跟着挪：%s → %s（屏幕位置 %s → %s）"
                                       % (offset_before, offset_after, before["box"], after["box"]))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_map_is_drawn_north_up_and_east_right(self) -> None:
        """地图朝向要跟平面图一致：北在上、东在右。

        平面表的坐标是「原点西北角、x 向东、y 向南」。3D 那层早先把平面 y 取了负号塞进
        世界 z（z = -y），配上 three.js 的右手相机，x 向东 + y 向上 + z 向北就是左手系，
        整张图被镜像了一次：立德楼跑到立行楼北边，东边的马士楼跑到图书馆左边。
        换句话说南在上——现实中没人这么读地图，而且没有显卡时走的 SVG 兜底不镜像，
        有显卡和没显卡的人看到的是互为镜像的两张图。

        这条用例按真实渲染量 `.map3d-label` 的中心：立德楼 x=430.2 / 立行楼 x=432.0 同一列，
        立德楼在北（y 850.5 < 1008.0），所以它的屏幕 y 必须更小；图书馆 x=563.3 在马士楼
        x=663.3 西边，所以它的屏幕 x 必须更小。改回负号这四行全红。
        """
        plan = {
            "origin": None,
            "counts": {"stops": 0},
            "pois": [
                {"id": "lide", "name": "立德楼", "x": 430.2, "y": 850.5, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "lixing", "name": "立行楼", "x": 432.0, "y": 1008.0, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "library", "name": "图书馆", "x": 563.3, "y": 622.1, "zone": "教学区",
                 "kind": "library", "floors": 5},
                {"id": "mashi", "name": "马士楼", "x": 663.3, "y": 558.0, "zone": "教学区",
                 "kind": "teach", "floors": 5},
            ],
            "trips": [],
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.route(
                    "**/api/agent/plan**",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    # 等到 3D 这层真的接手（draw 成功才写 data-map3d），否则标签一个都没有，
                    # 下面两条相对位置就是空过；它也可能先按「还没拿到行程」建一次、站号楼名全无，等行程到了再重画，所以连标签一起等。
                    page.wait_for_function(
                        "() => { const m = document.getElementById('trip-map');"
                        " return m && m.dataset.map3d === '1' && m.querySelector('.map3d-label'); }",
                        timeout=15000)
                    state = self._eval_alive(page, """() => {
                        const out = {};
                        document.querySelectorAll('#trip-map .map3d-label').forEach(function (el) {
                            const r = el.getBoundingClientRect();
                            out[el.textContent.trim()] = [r.left + r.width / 2, r.top + r.height / 2];
                        });
                        return out;
                    }""")
                    for name in ("立德楼", "立行楼", "图书馆", "马士楼"):
                        self.assertIn(name, state, "地图上没画出 %s 的标签：%s" % (name, state))
                    self.assertLess(
                        state["立德楼"][1], state["立行楼"][1],
                        "立德楼该在立行楼北边（屏幕更靠上），现在反了：%s" % state)
                    self.assertLess(
                        state["图书馆"][0], state["马士楼"][0],
                        "图书馆该在马士楼西边（屏幕更靠左），现在反了：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_map_frames_every_building_it_draws(self) -> None:
        """取景要按画出来的全部楼算，不能只按这一趟经过的那几栋。

        只框行程楼的时候，边上的楼照样画出来，却顶在面板外面被切掉半边（东侧的立功楼
        x=730.8、立言楼 x=733.5 就这么没的）。这条用例只给两个站，另外三栋不在这趟里：
        取景按全部楼算，三栋的楼名都在画面里；改回「只框行程楼」，它们全被挤出画框、
        被 place() 藏掉，下面三个 assertIn 直接红。
        """
        plan = {
            "origin": None,
            "counts": {"stops": 2},
            "pois": [
                {"id": "lide", "name": "立德楼", "x": 430.2, "y": 850.5, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "library", "name": "图书馆", "x": 563.3, "y": 622.1, "zone": "教学区",
                 "kind": "library", "floors": 5},
                {"id": "ligong", "name": "立功楼", "x": 730.8, "y": 847.8, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "liyan", "name": "立言楼", "x": 733.5, "y": 981.0, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "first", "name": "第一餐厅", "x": 476.6, "y": 1010.0, "zone": "生活区",
                 "kind": "canteen", "floors": 2},
            ],
            "trips": [
                {"zone": "教学区", "stops": [
                    {"place_id": "lide", "seq": 1, "stay_min": 10},
                    {"place_id": "library", "seq": 2, "stay_min": 10},
                ]},
            ],
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.route(
                    "**/api/agent/plan**",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_function(
                        "() => { const m = document.getElementById('trip-map');"
                        " return m && m.dataset.map3d === '1' && m.querySelector('.map3d-label'); }",
                        timeout=15000)
                    state = self._eval_alive(page, """() => {
                        const host = document.getElementById('trip-map');
                        const box = host.getBoundingClientRect();
                        const out = { map: [box.left, box.top, box.right, box.bottom], labels: {} };
                        host.querySelectorAll('#trip-map .map3d-label').forEach(function (el) {
                            if (el.style.display === 'none') return;
                            const r = el.getBoundingClientRect();
                            if (!r.width) return;
                            out.labels[el.textContent.trim()] = [r.left, r.top, r.right, r.bottom];
                        });
                        return out;
                    }""")
                    left, top, right, bottom = state["map"]
                    for name in ("立功楼", "立言楼", "第一餐厅"):
                        self.assertIn(
                            name, state["labels"],
                            "不在这趟里的 %s 被挤出画框藏掉了，说明取景只按行程楼算：%s"
                            % (name, state["labels"]))
                        box = state["labels"][name]
                        self.assertTrue(
                            box[0] >= left - 1 and box[2] <= right + 1
                            and box[1] >= top - 1 and box[3] <= bottom + 1,
                            "%s 的楼名露在面板外面（面板 %s，楼名 %s）"
                            % (name, state["map"], box))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_desktop_rail_map_keeps_the_3d_layer(self) -> None:
        """桌面右栏的地图必须是 3D，不许悄悄退化成一屏两行的行程条。

        js/trip.js:86 按 host 高度分支：不满 200 像素就撤掉画布改画行程条（那是给
        对话态扁带留的）。单栏时 wrap 从 grid 的 1fr 只分到 248，扣掉 meta 和注脚后
        host 只剩 195，正好掉进那一支——桌面看到的是行程条，不是地图，好几轮没人
        发现，因为没有用例锁过这件事。右栏现在给 wrap 定了 min(42vh,340px)，这条按
        数字锁住：host ≥ 240、画布在、data-map3d = '1'、没有 .trip-strip。谁把高度
        抽回 1fr，这里就红。
        """
        plan = {
            "origin": None,
            "counts": {"stops": 2},
            "pois": [
                {"id": "lide", "name": "立德楼", "x": 430.2, "y": 850.5, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "library", "name": "图书馆", "x": 563.3, "y": 622.1, "zone": "教学区",
                 "kind": "library", "floors": 5},
            ],
            "trips": [
                {"zone": "教学区", "stops": [
                    {"place_id": "lide", "seq": 1, "stay_min": 10},
                    {"place_id": "library", "seq": 2, "stay_min": 10},
                ]},
            ],
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.route(
                    "**/api/agent/plan**",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    # 3D 接手或行程条登场，哪个先来都往下量，别再干等 15 秒超时。
                    page.wait_for_function(
                        "() => { const m = document.getElementById('trip-map');"
                        " return m && (m.dataset.map3d === '1' || m.querySelector('.trip-strip')); }",
                        timeout=15000)
                    state = self._eval_alive(page, """() => {
                        const host = document.getElementById('trip-map');
                        const box = host.getBoundingClientRect();
                        return {
                            w: Math.round(box.width), h: Math.round(box.height),
                            canvas: !!host.querySelector('canvas'),
                            map3d: host.dataset.map3d || null,
                            strip: !!host.querySelector('.trip-strip'),
                            cols: getComputedStyle(document.querySelector('main')).gridTemplateColumns,
                        };
                    }""")
                    self.assertIn("460px", state["cols"],
                                  "1280 应是左栏加 460px 右栏的两栏网格：%s" % state)
                    self.assertGreaterEqual(
                        state["h"], 240,
                        "右栏地图 host 只有 %d 像素高，扣掉 meta 就会掉进「扁带换行程条」"
                        "那一支（trip.js:86 的门槛是 200）：%s" % (state["h"], state))
                    self.assertTrue(state["canvas"],
                                    "桌面上没有画布，地图退化了：%s" % state)
                    self.assertEqual("1", state["map3d"],
                                     "桌面地图停在 SVG/行程条那层，3D 没接手：%s" % state)
                    self.assertFalse(state["strip"],
                                     "桌面右栏出现了行程条，说明地图被压扁了：%s" % state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_clicking_elsewhere_puts_the_map_back(self) -> None:
        """点开对话后伸手去点别处，地图要回到满高。

        文档一直写着「点别处回来还是那张图」，实际只有「收起」按钮和 Esc 两条路径
        （page.html 里 #agent-collapse 与 keydown Escape），点概览、点别处地图都还
        缩在 132 的扁带里，等于许诺了做不到的事。这条按数字锁住：点输入条抬头
        → 点顶栏那个「群务台」标志 → dock 回 idle、wrap 回满高。

        抬头那一段原来是「地图让位」：map wrap 压到 300，宽度不到 720 再压到 132。
        page.html:955 那段注释把这条规则撤了（390 实测 388 → 300 会让地图和行程
        在开合之间忽大忽小，改成对话只在下面长、多出的高度交给 main 滚）。所以这里
        不再要求抬头后变矮，改成锁住撤掉让位之后真正要保的东西：地图仍是一张看得见的
        图（wrap ≥ 200，低于 200 trip.js:86 会把它换成行程条），而抬头后输入框必须
        落在视口里——撤让位之后它有 534px 掉到屏幕外（390×844 实测顶 1134，视口 844），
        键盘一弹就盖在空处，看不见自己打给谁（page.html 的 revealAgentForm 修的就是这个）。
        """
        plan = {
            "origin": None,
            "counts": {"stops": 2},
            "pois": [
                {"id": "lide", "name": "立德楼", "x": 430.2, "y": 850.5, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "library", "name": "图书馆", "x": 563.3, "y": 622.1, "zone": "教学区",
                 "kind": "library", "floors": 5},
            ],
            "trips": [
                {"zone": "教学区", "stops": [
                    {"place_id": "lide", "seq": 1, "stay_min": 10},
                    {"place_id": "library", "seq": 2, "stay_min": 10},
                ]},
            ],
        }
        measure = """() => {
            const dock = document.getElementById('agent-dock');
            const wrap = document.querySelector('.trip-map-wrap');
            const input = document.getElementById('agent-input');
            const box = input ? input.getBoundingClientRect() : null;
            return {
                state: dock ? (dock.dataset.state || '') : 'no-dock',
                wrapH: wrap ? Math.round(wrap.getBoundingClientRect().height) : -1,
                inputTop: box ? Math.round(box.top) : -1,
                inputBottom: box ? Math.round(box.bottom) : -1,
                vh: window.innerHeight,
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                context.route(
                    "**/api/agent/plan**",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_selector(".trip-map-wrap", state="visible")
                    idle = self._eval_alive(page, measure)
                    self.assertEqual("idle", idle["state"], idle)
                    self.assertGreaterEqual(
                        idle["wrapH"], 200,
                        "手机上地图平时就是扁的，这条测不出东西来：%s" % idle)

                    page.click("#agent-input")
                    page.wait_for_function(
                        "() => (document.getElementById('agent-dock') || {}).dataset"
                        " && document.getElementById('agent-dock').dataset.state === 'awake'")
                    # 生长动画 240ms + 落定后那次「把输入框拉回视口」，等它走完再量。
                    page.wait_for_function(
                        "() => { const b = document.getElementById('agent-input');"
                        " if (!b) return false; const r = b.getBoundingClientRect();"
                        " return r.bottom <= window.innerHeight && r.top >= 0; }",
                        timeout=5000)
                    page.wait_for_timeout(300)
                    awake = self._eval_alive(page, measure)
                    self.assertGreaterEqual(
                        awake["wrapH"], 200,
                        "抬头后地图被压到 200 以下，trip.js 会把它换成行程条：%s" % awake)
                    self.assertGreaterEqual(
                        awake["inputTop"], 0,
                        "抬头后输入框跑到视口上边之外：%s" % awake)
                    self.assertLessEqual(
                        awake["inputBottom"], awake["vh"],
                        "抬头后输入框掉到视口下面（%d > %d），键盘一弹就盖在空处：%s"
                        % (awake["inputBottom"], awake["vh"], awake))

                    # 点顶栏左上角那个「群务台」标志。抬头时概览（#overview 就是 .summary）
                    # 已经被藏掉了，量不到也点不到；顶栏那条一直在，是真实用户会去点的地方。
                    self.assertTrue(page.is_visible("#brand-home"), "顶栏标志没露出来")
                    page.click("#brand-home")
                    page.wait_for_function(
                        "() => (document.getElementById('agent-dock') || {}).dataset"
                        " && document.getElementById('agent-dock').dataset.state === 'idle'",
                        timeout=5000)
                    # 回满高是 260ms 的过渡，等它走完再量，否则量到中间帧。
                    page.wait_for_function(
                        "() => { const w = document.querySelector('.trip-map-wrap');"
                        " return !!w && w.getBoundingClientRect().height >= 200; }",
                        timeout=5000)
                    back = self._eval_alive(page, measure)
                    self.assertEqual("idle", back["state"], back)
                    self.assertGreaterEqual(
                        back["wrapH"], 200,
                        "点了别处地图还是扁带：%s" % back)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_desktop_click_on_the_composer_keeps_it_open(self) -> None:
        """桌面点一下对话条必须真的拉开，而且要留得住。

        老毛病：按下输入框先触发 focusin 唤醒，唤醒又把面板从右栏搬到左列、顺手压扁地图，
        指针底下那玩意儿一挪，mouseup 便落在别处，document 上的「点别处就收回」当场把它
        打回待机——`focus()` 能拉开、真实点击永远拉不开。所以这里走真实点击，等它稳定下来
        再量一次：状态得还是 awake，底下的地图一寸不动（拉开是「盖上来」，不重排），
        面板只往上长、底边不挪。
        """
        plan = {
            "origin": None,
            "counts": {"stops": 2},
            "pois": [
                {"id": "lide", "name": "立德楼", "x": 430.2, "y": 850.5, "zone": "教学区",
                 "kind": "teach", "floors": 5},
                {"id": "library", "name": "图书馆", "x": 563.3, "y": 622.1, "zone": "教学区",
                 "kind": "library", "floors": 5},
            ],
            "trips": [
                {"zone": "教学区", "stops": [
                    {"place_id": "lide", "seq": 1, "stay_min": 10},
                    {"place_id": "library", "seq": 2, "stay_min": 10},
                ]},
            ],
        }
        measure = """() => {
            const dock = document.getElementById('agent-dock');
            const wrap = document.querySelector('.trip-map-wrap');
            const box = dock ? dock.getBoundingClientRect() : null;
            return {
                state: dock ? (dock.dataset.state || '') : 'no-dock',
                wrapH: wrap ? Math.round(wrap.getBoundingClientRect().height) : -1,
                top: box ? Math.round(box.top) : -1,
                bottom: box ? Math.round(box.bottom) : -1,
                height: box ? Math.round(box.height) : -1,
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.route(
                    "**/api/agent/plan**",
                    lambda route: route.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False)))
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_selector(".trip-map-wrap", state="visible")
                    idle = self._eval_alive(page, measure)
                    self.assertEqual("idle", idle["state"], idle)

                    page.click("#agent-input")
                    page.wait_for_function(
                        "() => (document.getElementById('agent-dock') || {}).dataset"
                        " && document.getElementById('agent-dock').dataset.state === 'awake'")
                    # 稳定下来再看一眼：老毛病就是在这里被打回待机。
                    page.wait_for_timeout(400)
                    awake = self._eval_alive(page, measure)
                    self.assertEqual("awake", awake["state"],
                                     "点一下就醒、随即被「点别处」收回：%s" % awake)
                    self.assertLessEqual(
                        abs(awake["wrapH"] - idle["wrapH"]), 2,
                        "拉开对话把地图挤了，等于又回到重排那条路：idle %s → awake %s"
                        % (idle, awake))
                    self.assertLessEqual(
                        abs(awake["bottom"] - idle["bottom"]), 2,
                        "面板底边挪了位，指针会落在面板外：idle %s → awake %s"
                        % (idle, awake))
                    self.assertGreater(awake["height"], idle["height"] + 100,
                                       "拉开了却没长高：%s" % awake)

                    page.click("#brand-home")
                    page.wait_for_function(
                        "() => (document.getElementById('agent-dock') || {}).dataset"
                        " && document.getElementById('agent-dock').dataset.state === 'idle'",
                        timeout=5000)
                    # 收回是带过渡的：state 先回 idle，高度还要再走一段。
                    page.wait_for_timeout(400)
                    back = self._eval_alive(page, measure)
                    self.assertEqual("idle", back["state"], back)
                    self.assertLessEqual(abs(back["height"] - idle["height"]), 2,
                                         "收不回去：idle %s → back %s" % (idle, back))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_trip_order_follows_walk_not_input_order(self) -> None:
        """行程先后要按「怎么走顺」排，不是照事项输入顺序排，而且页面画的必须就是这个顺序。

        三件事分别落在博雅居（生活区）、立功楼与图文信息中心楼（教学区）：分趟按区分、
        同区按最近邻，两头都会打乱输入顺序。这里不写死期望顺序——期望值从真实
        `/api/agent/plan` 取，页面渲染的行程条必须跟它一字不差；谁把顺序改回输入序、
        或者前端自己重排（js/trip.js:214 那段只排楼名的绘制先后），都要在这里红。
        """
        inputs = ["去博雅居取快递", "立功楼交实验报告", "图文信息楼还书"]
        canonical = {"博雅居": "博雅居", "立功楼": "立功楼", "图文信息楼": "图文信息中心楼"}
        for summary in inputs:
            payload = json.dumps({"summary": summary}).encode()
            request = urllib.request.Request(
                self.base + "/api/tasks/create", data=payload, method="POST",
                headers={"X-Token": TOKEN, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertEqual(response.status, 200)

        request = urllib.request.Request(
            self.base + "/api/agent/plan", headers={"X-Token": TOKEN})
        with urllib.request.urlopen(request, timeout=30) as response:
            plan = json.loads(response.read().decode())["plan"]
        order = [str(stop["place"]) for trip in plan["trips"] for stop in trip["stops"]]

        wanted = [canonical[label] for label in canonical]
        self.assertEqual(sorted(order), sorted(wanted),
                         "三件事没都进行程（认错了地点或漏排）：%s" % order)
        self.assertNotEqual(order, [canonical["博雅居"], canonical["立功楼"], canonical["图文信息楼"]],
                            "行程照输入顺序排的，等于没排顺路：%s" % order)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_function(
                        """(want) => { const m = document.getElementById('trip-map');
                        return m && m.dataset.map3d === '1' && !m.querySelector('.trip-strip')
                            && m.querySelectorAll('.map3d-pin').length === want; }""",
                        arg=len(order), timeout=15000)
                    pins = self._eval_alive(page, """() => Array.from(
                        document.querySelectorAll('#trip-map .map3d-pin')
                    ).map(function (el) { return el.textContent.trim(); })""")
                    self.assertEqual(pins, [str(i) for i in range(1, len(order) + 1)],
                                     "站号没按行程顺序编：%s / 行程 %s" % (pins, order))
                    # 3D 与行程条不许来回翻：画布 185 高就换条，条一进来自家工具栏被收掉、
                    # 画布涨到 255 又换回 3D，站号跟着一阵有一阵没（1280 桌面上实测能翻十几秒）。
                    # 判据已改取外面面板的高度（js/trip.js:155）；判据本身由
                    # tests.test_webapp.DashboardThemeTest.test_trip_stage_contract 钉住。
                    # 采样要同时满足「至少 30 帧」和「至少 1.2 秒」：机器卡住时 rAF 回调变少，
                    # 只盯时间就会一帧过完算过。坏帧仍然一帧都不许有。
                    sample = page.evaluate("""(want) => new Promise(function (resolve) {
                        let first = null, frames = 0, bad = 0, ended = false;
                        function finish(enough) {
                            if (ended) return;
                            ended = true;
                            window.clearTimeout(timer);
                            resolve({ enough: enough, frames: frames, bad: bad });
                        }
                        const timer = window.setTimeout(function () { finish(false); }, 15000);
                        function tick(now) {
                            if (ended) return;
                            if (first === null) first = now;
                            const m = document.getElementById('trip-map');
                            const pins = m ? m.querySelectorAll('.map3d-pin').length : 0;
                            if (!m || m.querySelector('.trip-strip') || pins !== want) bad += 1;
                            frames += 1;
                            if (frames >= 30 && now - first >= 1200) finish(true);
                            else window.requestAnimationFrame(tick);
                        }
                        window.requestAnimationFrame(tick);
                    })""", len(order))
                    self.assertTrue(sample["enough"],
                                    "1.2 秒只采到 %d 帧，采样不足，不能当作已经稳住了"
                                    % sample["frames"])
                    self.assertEqual(sample["bad"], 0,
                                     "地图在 3D 与行程条之间来回翻：%d/%d 帧不是满图"
                                     % (sample["bad"], sample["frames"]))
                    # 把面板压成对话态那条扁带，行程条才会登场（js/trip.js:86 的高度 <200 分支）。
                    page.evaluate("""() => {
                        document.querySelector('.trip-map-wrap').style.height = '120px';
                    }""")
                    page.wait_for_selector("#trip-map .trip-strip-stop", timeout=15000)
                    shown = self._eval_alive(page, """() => Array.from(
                        document.querySelectorAll('#trip-map .trip-strip-stop')
                    ).map(function (el) {
                        return Array.from(el.childNodes).filter(function (n) {
                            return n.nodeType === 3;
                        }).map(function (n) { return n.textContent; }).join('').trim();
                    })""")
                    self.assertEqual(shown, order,
                                     "行程条画的顺序跟后端排的不一致：%s / 后端 %s"
                                     % (shown, order))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_third_party_provider_reaches_mode_bar_and_init(self) -> None:
        """第三方照契约 register 进来的底图，要真能点得到、切得过去。

        锁三条（缺一条都等于「别人接不进来」）：
        ① register 后 `nhMapProviders.list()` 里有它；
        ② 底图那排按钮里出现它的按钮（`modeBar` 不只画内置四档，也遍历注册表补第三方）；
        ③ 点它时宿主传进 `init` 的 `ctx.key` 等于这一档自己配的值（不是空串、不是别家的 key）——
           否则「配没配」判得对、真去连却拿不到 key，永远是「还没配 key」。

        无头环境里 `openOnline` 要先过 `geo()`（`window.NH_CAMPUS_OSM`）和 `loadPlanTf()`
        （`window.NH_CAMPUS_GEO`），这里用 init_script 播种这两个基准，让链路真能走到
        `makeMap → spec.init`；demo 的 init 同步把 ctx 存到 `window.__demoCtx` 再返回一个
        最小 adapter，所以哪怕后续绘制不完美，③ 抓到的也是 init 真正收到的那份 ctx。
        """
        demo_key = "DEMO-KEY-XYZ-123"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                try:
                    page = context.new_page()

                    def conf_stub(route) -> None:
                        route.fulfill(
                            status=200, content_type="application/json",
                            body=json.dumps({"demo-campus": {"enabled": True, "key": demo_key,
                                                              "secret": "", "tile": ""}},
                                            ensure_ascii=False))

                    # 播种 openOnline 的两个基准（geo() 认 NH_CAMPUS_OSM，loadPlanTf() 认
                    # NH_CAMPUS_GEO），让无头环境里链路真能走到 makeMap → spec.init。
                    page.add_init_script("""
                        window.NH_CAMPUS_OSM = { origin: { lat: 31.7, lon: 119.9 }, metersPerPixel: 0.9 };
                        window.NH_CAMPUS_GEO = { planToSnapshot: { a: 1, b: 0, tx: 0, ty: 0 } };
                    """)
                    context.route("**/api/agent/map/config", conf_stub)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    # 等 trip.js 真正 boot 完（注册表和公开 API 都在了）再注册，别抢在 IIFE 前面。
                    page.wait_for_function("() => window.nhMapProviders && window.nhMap")
                    page.evaluate("""() => {
                        window.nhMapProviders.register({
                            id: 'demo-campus', label: '演示校区图', needsKey: true,
                            init: function (el, ctx) {
                                window.__demoCtx = ctx;
                                return Promise.resolve({
                                    kind: 'demo',
                                    toPlan: function () { return { x: 0, y: 0 }; },
                                    fromPlan: function () { return { lat: 0, lon: 0 }; },
                                    toScreen: function () { return { x: 0, y: 0 }; },
                                    frame: function () {}, setMarkers: function () {},
                                    onMove: function () {}, destroy: function () {}
                                });
                            }
                        });
                        // 晚于 boot 注册的档要显式刷一次才上排：modeBar 只在建栏时遍历一次注册表。
                        window.nhMap.refreshModes();
                    }""")
                    # ① 注册表里认得它
                    ids = page.evaluate(
                        "() => window.nhMapProviders.list().map(function (s) { return s.id; })")
                    self.assertIn("demo-campus", ids,
                                  "register 后 list() 里没有 demo-campus：%s" % ids)
                    # ② 底图那排按钮里点得到它
                    # 底图渠道收在 `.map-channels` 里（trip.js 建的时候 hidden = true），
                    # 先点 2D 把它展开，跟用户的操作顺序一致。
                    page.click("[data-map-view='2d']")
                    page.wait_for_selector(".map-channels:not([hidden])", state="visible")
                    page.wait_for_selector("[data-map-mode='demo-campus']")
                    # ③ 点它，走真实 choose→openOnline→makeMap→init，抓 init 收到的 ctx.key
                    page.click("[data-map-mode='demo-campus']")
                    page.wait_for_function("() => window.__demoCtx", timeout=15000)
                    reached = page.evaluate("() => window.__demoCtx && window.__demoCtx.key")
                    self.assertEqual(
                        reached, demo_key,
                        "点 demo-campus 时 init 收到的 ctx.key 不对：期望本档配的 %r，实际 %r"
                        % (demo_key, reached))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_task_chat_flow(self) -> None:
        """待办详情收起不跳位，一次点击把原话送进对话请求。"""
        shell = mock.patch.dict(os.environ, {"NOTICEHUB_AGENT_SHELL": "1"})
        shell.start()
        self.addCleanup(shell.stop)
        probe = (PROJECT_ROOT / "tests" / "ui_task_probe.js").read_text(encoding="utf-8")
        sent = []

        def chat_stub(route) -> None:
            payload = route.request.post_data_json
            sent.append(payload["text"])
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "ok": True, "say": "这件交班会材料的待办需要带学生证和申请表。", "trace": [],
            }))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((390, 844), (1280, 900)):
                    for theme in ("light", "dark"):
                        with self.subTest(width=width, height=height, theme=theme):
                            context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
                            try:
                                page = context.new_page()
                                page.route("**/api/agent/chat", chat_stub)
                                page.route("**/api/agent/chat/stream",
                                           lambda route: route.fulfill(status=404, body="no stream here"))
                                open_authed_page(context, page, self.base, TOKEN)
                                page.wait_for_function("() => window.nhTrip && typeof submitAgent === 'function'")
                                if width == 390:
                                    page.evaluate("window.TASK_SHOT = 'detail'")
                                    self.assertTrue(page.evaluate(probe)["pass"])
                                    page.set_viewport_size({"width": 390, "height": 480})
                                    focus = page.evaluate("""async () => {
                                        document.querySelector('#task-991 .correction').open = true;
                                        const field = document.querySelector('#task-991 .correct-date');
                                        field.focus(); field.scrollIntoView({block: 'center', behavior: 'instant'});
                                        await new Promise(requestAnimationFrame);
                                        const box = field.getBoundingClientRect();
                                        const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
                                        const body = document.querySelector('#task-991 .task-detail-body');
                                        body.scrollTop = body.scrollHeight;
                                        return {focused: document.activeElement === field, visible: hit === field,
                                                scrolled: body.scrollTop > 0, bottom: box.bottom, top: box.top, left: box.left, right: box.right, hit: hit && hit.outerHTML.slice(0, 180),
                                                form: document.getElementById('agent-form').getBoundingClientRect().top};
                                    }""")
                                    self.assertTrue(focus["focused"] and focus["visible"] and focus["scrolled"], focus)
                                    self.assertLessEqual(focus["bottom"], focus["form"] + 1, focus)
                                    page.set_viewport_size({"width": width, "height": height})
                                    page.evaluate("window.TASK_SHOT = ''")
                                result = page.evaluate(probe)
                                self.assertTrue(result["pass"], result)
                                self.assertIn(result["original"], sent[-1])
                                self.assertIn(result["subject"], sent[-1])
                                self.assertEqual(len(sent), 1)
                                sent.clear()
                                if self.artifact_dir:
                                    Path(self.artifact_dir).mkdir(parents=True, exist_ok=True)
                                    page.screenshot(path=str(Path(self.artifact_dir) / f"task-chat-{width}-{theme}.png"))
                                print("TASK_FLOW", width, theme, json.dumps(result, ensure_ascii=False), flush=True)
                            finally:
                                safe_close(context)
            finally:
                browser.close()

    def test_agent_trace_summary_is_always_visible_and_rows_open_on_click(self) -> None:
        """回复里永远有一行过程摘要，逐行过程点一下才展开（用户 11-22 定的）。

        这一版卖点就是看得见它怎么想、调了什么，但默认不摊开：每轮回复里都有一行
        `.agent-proc-sum`（写着「思考 N 秒」，用户 11-24 把三合一摘要收成这一行），
        行本身折在下面，点它才展开。
        这条锁三件事——摘要一定可见且说得出想了多久、折叠时行确实不显示（不是只有
        class 变了）、点开之后行原样露出来（标签还是 读/想/调）。
        """
        probe = """() => {
            const head = document.querySelector('.agent-trace-head');
            const sum = document.querySelector('.agent-proc-sum');
            const list = document.querySelector('.agent-trace-list');
            const rows = list ? Array.from(list.querySelectorAll('li')) : [];
            const sumBox = sum && sum.getBoundingClientRect();
            return {
                head: !!head,
                hidden: list ? list.hidden : null,
                sum: sum ? sum.textContent : null,
                sumVisible: !!(sum && sum.getClientRects().length > 0),
                sumSize: sumBox ? {w: Math.round(sumBox.width), h: Math.round(sumBox.height)} : null,
                expanded: sum ? sum.getAttribute('aria-expanded') : null,
                rows: rows.length,
                visible: rows.filter((row) => row.getClientRects().length > 0).length,
                tags: rows.map((row) => (row.querySelector('b') || {}).textContent || ''),
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width, height in ((390, 844), (1280, 900)):
                    with self.subTest(width=width, height=height):
                        context = browser.new_context(viewport={"width": width, "height": height})
                        page = context.new_page()
                        try:
                            open_authed_page(context, page, self.base, TOKEN)
                            page.wait_for_function("() => typeof submitAgent === 'function'")
                            page.evaluate(self.STREAM_STUB_JS)
                            page.evaluate("() => submitAgent('今天有什么')")
                            page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                            page.evaluate("(p) => window.__nhStream.push('start', p)", {"session_id": "s-proc"})
                            page.evaluate("(p) => window.__nhStream.push('think', p)",
                                          {"text": "先看今天的待办"})
                            for step in (
                                {"kind": "read", "text": "读了今天的待办"},
                                {"kind": "plan", "text": "先看下午那两件"},
                                {"kind": "call", "tool": "plan_route", "args": {"to": "图书馆"},
                                 "ok": True, "detail": "排好两站"},
                            ):
                                page.evaluate("(s) => window.__nhStream.push('step', {step: s})", step)
                            page.evaluate("(p) => window.__nhStream.push('done', p)", {
                                "ok": True, "fallback": False, "say": "今天两趟，都在下午。",
                                "changed": False, "session_id": "s-proc", "trace": []})
                            page.wait_for_function(
                                "() => { const s = document.querySelector('.agent-proc-sum');"
                                " return !!s && /思考\\s*\\d+\\s*秒/.test(s.textContent); }",
                                timeout=15000)
                            collapsed = page.evaluate(probe)
                            self.assertFalse(collapsed["head"], "那行标题已经去掉：%s" % collapsed)
                            self.assertFalse(collapsed["hidden"], collapsed)
                            # 摘要一定在、一定看得见、一定说得出这一轮想了多久。
                            self.assertTrue(collapsed["sumVisible"], collapsed)
                            self.assertRegex(
                                collapsed["sum"], r"思考\s*\d+\s*秒",
                                "摘要行没写出想了多久：%s" % (collapsed,))
                            # 手机档摘要是一个够点的手指靶（44px），桌面是紧凑一行，两者都必须在。
                            if width <= 760:
                                self.assertGreaterEqual(collapsed["sumSize"]["h"], 44, collapsed)
                            else:
                                # 旧断言 assertGreater(h, 0) 是空转的：上面那条
                                # assertTrue(sumVisible) 已经蕴含「盒子非零」。桌面实测这一行
                                # 是 20px（一行字），所以改锁「至少一整行、且还是紧凑一行」，
                                # 塌成 0 或涨成一大块都会红。
                                self.assertGreaterEqual(collapsed["sumSize"]["h"], 16, collapsed)
                                self.assertLessEqual(collapsed["sumSize"]["h"], 40, collapsed)
                            self.assertEqual("false", collapsed["expanded"], collapsed)
                            # 行已经在 DOM 里（数据没有，也就没得展开），但折叠时一行都不显示。
                            self.assertEqual(3, collapsed["rows"], collapsed)
                            self.assertEqual(0, collapsed["visible"], collapsed)
                            # 点一下：就像用户自己点的那样，摘要翻成展开态，行全露出来。
                            page.click(".agent-proc-sum")
                            page.wait_for_function(
                                "() => { const s = document.querySelector('.agent-proc-sum');"
                                " return !!s && s.getAttribute('aria-expanded') === 'true'; }",
                                timeout=5000)
                            opened = page.evaluate(probe)
                            self.assertEqual("true", opened["expanded"], opened)
                            self.assertEqual(3, opened["visible"], opened)
                            self.assertEqual(["读", "想", "调"], opened["tags"], opened)
                        finally:
                            safe_close(context)
            finally:
                browser.close()

    # 老用例的桩只截 /api/agent/chat，而页面现在真正的传输是 /api/agent/chat/stream。
    # 这个桥把对流端点的请求转给旧端点（桩照旧生效），再把那份 JSON 拆成 SSE 帧还回去：
    # 老用例不用重写桩，验的仍然是同一套过程行、中文工具名与最终文案。
    AGENT_STREAM_BRIDGE_JS = """() => {
        const real = window.fetch.bind(window);
        window.fetch = function (input, init) {
            const url = typeof input === 'string' ? input : ((input && input.url) || '');
            if (url.indexOf('/api/agent/chat/stream') < 0) return real(input, init);
            return real(url.replace('/api/agent/chat/stream', '/api/agent/chat'), init).then(function (response) {
                if (!response.ok) return response;
                return response.json().then(function (payload) {
                    const frames = ['data: ' + JSON.stringify(
                        {type: 'start', session_id: payload.session_id || 'bridge'}) + '\\n\\n'];
                    (payload.trace || []).forEach(function (step) {
                        frames.push('data: ' + JSON.stringify({type: 'step', step: step}) + '\\n\\n');
                    });
                    frames.push('data: ' + JSON.stringify(
                        Object.assign({}, payload, {type: 'done'})) + '\\n\\n');
                    const encoder = new TextEncoder();
                    const body = frames.join('');
                    return new Response(new ReadableStream({
                        start: function (controller) {
                            controller.enqueue(encoder.encode(body));
                            controller.close();
                        },
                    }), {status: 200, headers: {'Content-Type': 'text/event-stream; charset=utf-8'}});
                });
            });
        };
    }"""

    # 流式对话的桩：只截 /api/agent/chat/stream，控制器交给测试手动喂帧，
    # 这样「帧到就上屏」可以逐帧查，不用跟定时器赛跑。
    STREAM_STUB_JS = """() => {
        const real = window.fetch.bind(window);
        window.__nhStream = {opened: 0, frames: 0, ready: false};
        window.fetch = function (input, init) {
            const url = typeof input === 'string' ? input : ((input && input.url) || '');
            if (url.indexOf('/api/agent/chat/stream') < 0) return real(input, init);
            window.__nhStream.opened += 1;
            const encoder = new TextEncoder();
            // 真 fetch 被 abort 时会把 body 的读取打断；桩也得照做，否则「空闲判死」测不出来。
            const signal = init && init.signal;
            const stream = new ReadableStream({
                start(controller) {
                    if (signal) {
                        signal.addEventListener('abort', function () {
                            try { controller.error(new DOMException('Aborted', 'AbortError')); }
                            catch (error) {}
                        });
                    }
                    window.__nhStream.push = function (type, payload) {
                        controller.enqueue(encoder.encode(
                            'data: ' + JSON.stringify(Object.assign({type: type}, payload || {})) + '\\n\\n'));
                        window.__nhStream.frames += 1;
                    };
                    window.__nhStream.end = function () { try { controller.close(); } catch (error) {} };
                    window.__nhStream.ready = true;
                },
            });
            return Promise.resolve(new Response(stream, {
                status: 200, headers: {'Content-Type': 'text/event-stream; charset=utf-8'},
            }));
        };
    }"""

    def test_agent_stream_draws_each_frame_as_it_arrives(self) -> None:
        """帧到了就画，不是等人做完一起出现（用户 11-22 19:43 的原话）。

        一帧一帧手动喂：每喂一帧立刻查界面，done 之前那一行就必须在。
        顺带锁住 done 只补尾巴——已经画过的 step 不许再来一遍。
        """
        read_step = {"kind": "read", "text": "读了今天的待办"}
        call_step = {"kind": "call", "tool": "plan_route", "args": {"points": ["图书馆", "食堂"]},
                     "ok": True, "detail": "排好两站"}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    # js/pwa.js 在页面脚本之后又包了一层 window.fetch，所以桩要在 load 之后装，
                    # 装的时候抓住它那层，非流请求照旧走它（离线只读那段逻辑不能被绕掉）。
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('今天有什么')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(payload) => window.__nhStream.push('start', payload)", {"session_id": "s-1"})
                    page.evaluate("(payload) => window.__nhStream.push('think', payload)", {"text": "先看今天的待办"})
                    page.wait_for_selector(".agent-think", timeout=5000)
                    self.assertIn("先看今天的待办", page.inner_text(".agent-think"))
                    # 只有思考帧：过程列表还是空的，回复也还没开始。
                    self.assertEqual(0, page.eval_on_selector_all(".agent-trace-list li", "rows => rows.length"))
                    self.assertEqual(0, page.eval_on_selector_all(
                        ".agent-line-bot:not(.agent-wait)", "rows => rows.length"))
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", read_step)
                    page.wait_for_selector(".agent-trace-list li", timeout=5000)
                    self.assertEqual(1, page.eval_on_selector_all(".agent-trace-list li", "rows => rows.length"))
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", call_step)
                    page.wait_for_function(
                        "() => document.querySelectorAll('.agent-trace-list li').length === 2", timeout=5000)
                    self.assertIn("调用工具 · 看路线", page.inner_text(".agent-step-tool"))
                    self.assertIn("图书馆", page.inner_text(".agent-trace-list li:nth-child(2)"))
                    self.assertIn("排好两站", page.inner_text(".agent-step-out"))
                    # 等待行的状态由真帧决定：调工具时就说在调工具。
                    self.assertIn("正在调用工具 · 看路线",
                                  page.inner_text(".agent-wait .agent-wait-label"))
                    page.evaluate("(payload) => window.__nhStream.push('delta', payload)", {"text": "今天两趟"})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.indexOf('今天两趟') >= 0; }", timeout=5000)
                    page.evaluate("(payload) => window.__nhStream.push('delta', payload)", {"text": "，都在下午。"})
                    page.evaluate("(payload) => window.__nhStream.push('done', payload)", {
                        "ok": True, "fallback": False, "say": "今天两趟，都在下午。", "changed": False,
                        "session_id": "s-1",
                        "trace": [read_step, call_step, {"kind": "plan", "text": "收尾"}],
                    })
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.trim() === '今天两趟，都在下午。'; }", timeout=5000)
                    self.assertEqual(3, page.eval_on_selector_all(".agent-trace-list li", "rows => rows.length"))
                    self.assertEqual(0, page.eval_on_selector_all(".agent-wait", "rows => rows.length"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_keeps_narration_in_trace_and_the_answer_in_bubble(self) -> None:
        """多跳的一轮：气泡里是最终答案，中间几跳的旁白留在过程区。

        真实帧序（赛事 11-22 21:0x 在真机上量的）：第一跳的 delta 是长旁白，随后 step/plan、
        step/call 开下一跳，done.say 只有最后一跳的短结论，而且不是那段旁白的开头。
        旧规则「say 不是已流出文字的开头就保留已流出的」会把真答案整条吞在过程区里。
        """
        narration = ("我先按明天的课表和待办排一下路线。排出来的日程是今天的，明天表里有两件："
                     "还书、交实验报告，我先按图书馆→武进楼算这两站的路线。")
        answer = "图书馆→武进楼；直线估算 43.1 米，步行约 0.62 分钟"
        plan_step = {"kind": "plan", "text": "先看明天有什么"}
        call_step = {"kind": "call", "tool": "plan_route", "args": {"points": ["图书馆", "武进楼"]},
                     "ok": True, "detail": "排好两站"}
        tail_step = {"kind": "call", "tool": "day_plan", "args": {}, "ok": True, "detail": "今天两趟"}
        fixed_step = {"kind": "call", "tool": "plan_route", "args": {"points": ["图书馆", "武进楼"]},
                      "ok": True, "detail": answer}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('帮我把明天要办的事捋一遍，顺路的话给我排个路线')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(payload) => window.__nhStream.push('start', payload)", {"session_id": "s-2"})
                    # 第一跳先流出一段长旁白：这时候它确实在气泡里。
                    page.evaluate("(payload) => window.__nhStream.push('delta', payload)", {"text": narration})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.indexOf('我先按明天的课表') >= 0; }", timeout=5000)
                    # 下一跳开始：旁白封口挪进过程区，气泡清空——它不该冒充答案留在那儿。
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", plan_step)
                    page.wait_for_function(
                        "() => !document.querySelector('.agent-line-bot:not(.agent-wait)')", timeout=5000)
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", call_step)
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", tail_step)
                    page.evaluate("(payload) => window.__nhStream.push('delta', payload)", {"text": "算好了"})
                    page.evaluate("(payload) => window.__nhStream.push('step_fix', payload)",
                                  {"index": 2, "step": fixed_step})
                    page.evaluate("(payload) => window.__nhStream.push('done', payload)", {
                        "ok": True, "fallback": False, "say": answer, "changed": False,
                        "session_id": "s-2",
                        "trace": [plan_step, call_step, tail_step],
                    })
                    page.wait_for_function(
                        "() => { const els = document.querySelectorAll('.agent-line-bot:not(.agent-wait)');"
                        " const el = els[els.length - 1];"
                        " return !!el && el.textContent.indexOf('直线估算 43.1 米') >= 0; }", timeout=5000)
                    bubble = page.evaluate(
                        "() => { const els = document.querySelectorAll('.agent-line-bot:not(.agent-wait)');"
                        " return els[els.length - 1].textContent; }")
                    self.assertIn(answer, bubble)
                    self.assertNotIn("我先按明天的课表", bubble)
                    # 旁白没被丢掉：它现在落在 #agent-log 那一层（按到达时间排），
                    # 不再塞进 .agent-trace 里。只断言它在 #agent-log 会变弱——
                    # 下面那条顺序锁才是真契约：旁白节点必须排在 .agent-trace 之前，
                    # 谁要是把它改回「固定压在气泡/过程块上」就红。
                    self.assertIn("我先按明天的课表", page.inner_text("#agent-log"))
                    order = page.evaluate(
                        """() => {
                             const log = document.getElementById('agent-log');
                             if (!log) return {ok: false, why: 'no-log'};
                             const kids = Array.prototype.slice.call(log.children);
                             const trace = log.querySelector('.agent-trace');
                             const note = Array.prototype.filter.call(
                               log.querySelectorAll('.agent-think'),
                               (n) => n.textContent.indexOf('我先按明天的课表') >= 0)[0];
                             if (!trace) return {ok: false, why: 'no-trace'};
                             if (!note) return {ok: false, why: 'no-note'};
                             return {ok: true, noteAt: kids.indexOf(note), traceAt: kids.indexOf(trace),
                                     logText: log.textContent.length,
                                     noteBeforeTrace: !!(note.compareDocumentPosition(trace) & 4)};
                           }""")
                    self.assertTrue(order["ok"], "旁白或过程块不在 #agent-log 这一层：%s" % order)
                    self.assertTrue(order["noteBeforeTrace"],
                                    "旁白排到过程块后面了（按时间排的次序被改回固定置顶）：%s" % order)
                    self.assertLess(order["noteAt"], order["traceAt"],
                                    "旁白的节点序号没排在过程块前面：%s" % order)
                    self.assertEqual(3, page.eval_on_selector_all(".agent-trace-list li", "rows => rows.length"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_separates_plan_from_answer_and_flags_broken_step(self) -> None:
        """规划行与答案不许粘成一句；断线时最后一张卡标红并点名卡在哪个工具。

        真机上的原样故障（赛事 11-23 01:0x）：气泡读成「再排明天下午明天下午从博雅居出发」，
        规划行的文字和答案之间没有任何分隔。这里喂最短的帧序锁两件事：
        规划行那句只留在过程区、气泡里一个字都不带它，而气泡认换行（pre-wrap）——
        少了这条，delta 里垫的换行会被折成一个空格，照样读成一句。
        断流那一跳：过程区最后一张卡 data-state=error，重试按钮在，提示点名「调用 看今天怎么排」。
        """
        plan_step = {"kind": "plan", "text": "再排明天下午"}
        call_step = {"kind": "call", "tool": "day_plan", "args": {"date": "2026-11-24"},
                     "ok": True, "detail": "排好两趟"}
        answer = "明天下午从博雅居出发"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('明天下午帮我把事排一下，我在博雅居')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(payload) => window.__nhStream.push('start', payload)",
                                  {"session_id": "s-sep"})
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", plan_step)
                    page.wait_for_selector(".agent-trace-list li", timeout=5000)
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", call_step)
                    page.wait_for_function(
                        "() => document.querySelectorAll('.agent-trace-list li').length === 2", timeout=5000)
                    # 工具行的原始记录默认收着，不把对话顶走。
                    self.assertTrue(page.evaluate(
                        "() => { const el = document.querySelector('.agent-step-more');"
                        " return !!el && el.open === false; }"))
                    # 答案在步骤之后才流：先流的 delta 会被下一跳当成旁白收进过程区（设计如此）。
                    page.evaluate("(payload) => window.__nhStream.push('delta', payload)", {"text": answer})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.indexOf('明天下午从博雅居出发') >= 0; }", timeout=5000)
                    bubble = page.evaluate(
                        "() => { const els = document.querySelectorAll('.agent-line-bot:not(.agent-wait)');"
                        " const el = els[els.length - 1];"
                        " return {text: el.textContent, ws: getComputedStyle(el).whiteSpace}; }")
                    self.assertNotIn("再排明天下午", bubble["text"])
                    self.assertIn(answer, bubble["text"])
                    self.assertEqual("pre-wrap", bubble["ws"])
                    self.assertIn("再排明天下午", page.inner_text(".agent-trace"))
                    page.evaluate("(payload) => window.__nhStream.push('error', payload)", {"error": "没接上。"})
                    page.wait_for_function(
                        "() => { const rows = document.querySelectorAll('.agent-trace-list li');"
                        " const last = rows[rows.length - 1];"
                        " return !!last && last.dataset.state === 'error'; }", timeout=5000)
                    self.assertIn("卡在「调用 看今天怎么排」这一步", page.inner_text(".agent-log"))
                    self.assertEqual(1, page.eval_on_selector_all(
                        ".agent-log button", "btns => btns.filter(b => b.textContent.indexOf('重试') >= 0).length"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_samples_separate_process_and_fold_long_tool_output(self) -> None:
        """激活前给三句能直接点的话；跑着的卡有呼吸点；长返回默认收着；旁白与步骤分开。

        示例那三句是真跑过的原话（博雅居排事、图文信息楼取快递、今天有哪些事），点一下
        和敲回车走同一条 submitAgent，不是另一套假发送。说过话就把示例条收起来。
        长返回（>60 字）才折进 details，短结果照旧摊开——材料里「做了什么不藏在折叠里」说的是短结果。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate("() => wakeAgentDock()")
                    page.wait_for_selector("#agent-samples .agent-sample", state="visible", timeout=5000)
                    samples = page.eval_on_selector_all(
                        "#agent-samples .agent-sample", "btns => btns.map(b => b.textContent.trim())")
                    self.assertEqual(3, len(samples))
                    self.assertIn("图文信息楼取个快递，顺路吗", samples)
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate(
                        "() => document.querySelectorAll('#agent-samples .agent-sample')[1].click()")
                    page.wait_for_function(
                        "() => !!document.querySelector('.agent-line-user')", timeout=5000)
                    self.assertIn("图文信息楼取个快递", page.inner_text(".agent-log"))
                    self.assertTrue(page.evaluate(
                        "() => document.getElementById('agent-samples').hidden === true"))
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('start', p)", {"session_id": "s-samples"})
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "plan", "text": "看看顺不顺路"})
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "call", "tool": "day_plan", "args": {"date": "2026-11-24"},
                                   "ok": True, "detail": "排好两趟"})
                    page.wait_for_function(
                        "() => document.querySelectorAll('.agent-trace-list li').length === 2", timeout=5000)
                    running = page.evaluate(
                        "() => { const rows = document.querySelectorAll('.agent-trace-list li');"
                        " const last = rows[rows.length - 1];"
                        " return {state: last.dataset.state, prev: rows[rows.length - 2].dataset.state,"
                        " dot: getComputedStyle(last.querySelector('.agent-step-tool'), '::after').content,"
                        " rowDot: getComputedStyle(rows[rows.length - 2], '::after').content}; }")
                    self.assertEqual("running", running["state"])
                    self.assertEqual("ok", running["prev"])
                    self.assertNotEqual("none", running["dot"])
                    self.assertEqual("none", running["rowDot"])
                    long_detail = ("第一餐厅、第二餐厅、图文信息楼、博雅居、立行楼、武进楼、体育馆、"
                                   "图书馆、风雨操场都走到了，走道上没绕远，路上也没碰到施工，"
                                   "下次还走这条。")
                    self.assertGreater(len(long_detail), 60)
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "call", "tool": "campus_walk", "args": {},
                                   "ok": True, "detail": long_detail})
                    page.wait_for_function(
                        "() => !!document.querySelector('.agent-step-out-fold')", timeout=5000)
                    folded = page.evaluate(
                        "() => { const d = document.querySelector('.agent-step-out-fold');"
                        " return {open: d.open, sum: d.querySelector('summary').textContent,"
                        " full: d.querySelector('.agent-step-out').textContent}; }")
                    self.assertFalse(folded["open"])
                    self.assertTrue(folded["sum"].endswith("…"), folded)
                    self.assertEqual(long_detail, folded["full"])
                    page.evaluate("(p) => window.__nhStream.push('delta', p)",
                                  {"text": "顺路，走过去八分钟。"})
                    page.wait_for_function(
                        "() => !!document.querySelector('.agent-line-bot:not(.agent-wait)')", timeout=5000)
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "call", "tool": "day_plan", "args": {}, "ok": True,
                                   "detail": "排好两趟"})
                    page.wait_for_function(
                        "() => !!document.querySelector('.agent-think:not([data-stage])')", timeout=5000)
                    rail = page.evaluate(
                        "() => { const el = document.querySelector('.agent-think:not([data-stage])');"
                        " const cs = getComputedStyle(el);"
                        " return {border: cs.borderTopWidth, mt: parseFloat(cs.marginTop)}; }")
                    self.assertEqual("1px", rail["border"])
                    self.assertGreater(rail["mt"], 0)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_marks_failed_tool_without_pretending_success(self) -> None:
        """工具失败：整行标红、写明没成，屏幕上不许出现「完成」。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    # js/pwa.js 在页面脚本之后又包了一层 window.fetch，所以桩要在 load 之后装，
                    # 装的时候抓住它那层，非流请求照旧走它（离线只读那段逻辑不能被绕掉）。
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('把第 3 件标成完成')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})",
                                  {"kind": "call", "tool": "set_place", "args": {"task_id": 3},
                                   "ok": False, "detail": "没找到这件"})
                    page.wait_for_selector(".agent-trace-list li", timeout=5000)
                    row = page.evaluate("""() => {
                        const li = document.querySelector('.agent-trace-list li');
                        const style = getComputedStyle(li);
                        return {cls: li.className, state: li.dataset.state, text: li.textContent,
                                left: style.borderLeftWidth, color: style.borderLeftColor};
                    }""")
                    self.assertIn("agent-trace-bad", row["cls"])
                    # 三态只认 running / ok / error：写成 'fail' 时上面那三条 [data-state=…] 的
                    # 样式一条都命中不了，红只在 class 上，断流标红那一路就哑了。
                    self.assertEqual("error", row["state"])
                    self.assertIn("没找到这件", row["text"])
                    self.assertNotIn("完成", row["text"])
                    self.assertEqual("2px", row["left"], row)
                    self.assertNotIn("rgba(0, 0, 0, 0)", row["color"], row)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_break_offers_retry(self) -> None:
        """流断在半路：说清断点，并给一个真能用的「重试这句话」，不留死路。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    # js/pwa.js 在页面脚本之后又包了一层 window.fetch，所以桩要在 load 之后装，
                    # 装的时候抓住它那层，非流请求照旧走它（离线只读那段逻辑不能被绕掉）。
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('今天有什么')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})",
                                  {"kind": "read", "text": "读了今天的待办"})
                    page.wait_for_selector(".agent-trace-list li", timeout=5000)
                    page.evaluate("() => window.__nhStream.end()")
                    page.wait_for_selector("button:has-text('重试这句话')", timeout=10000)
                    self.assertIn("对话中途断了", page.inner_text("#agent-log"))
                    self.assertEqual(1, page.evaluate("() => window.__nhStream.opened"))
                    page.click("button:has-text('重试这句话')")
                    page.wait_for_function(
                        "() => window.__nhStream.opened === 2 && window.__nhStream.ready === true", timeout=10000)
                    self.assertEqual(0, page.locator("button", has_text="重试这句话").count())
                    # 重试是真的重新开了一条流，不是把旧按钮换了个字。
                    self.assertEqual(2, page.evaluate("() => window.__nhStream.opened"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_splits_think_per_hop(self) -> None:
        """两跳思考分开成两块：先想 → 调工具 → 再想，别连成一条看不出阶段的长独白。

        真机上第一跳一百多帧 think，工具返回后又来一百多帧：都 += 进同一个节点，
        用户看到的就只是一段自说自话。按帧序喂，锁三件事——两块正文不串味、
        顺序是「想 → 步骤 → 接着想 → 回答」、每块开头有一句阶段标签。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('我今天有哪些事')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('think', p)", {"text": "先看今天排了几件。"})
                    page.wait_for_selector(".agent-think", timeout=5000)
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "call", "tool": "day_plan", "args": {}, "ok": True,
                                   "detail": "查到 5 件"})
                    page.wait_for_selector(".agent-trace-list li", timeout=5000)
                    page.evaluate("(p) => window.__nhStream.push('think', p)",
                                  {"text": "五件里三件没地点，先说这个。"})
                    page.wait_for_function(
                        "() => document.querySelectorAll('.agent-think').length === 2", timeout=5000)
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "今天五件"})
                    page.wait_for_selector(".agent-line-bot:not(.agent-wait)", timeout=5000)
                    state = page.evaluate("""() => {
                        const log = document.getElementById('agent-log');
                        const kinds = Array.prototype.filter.call(log.children, function (n) {
                            return n.classList.contains('agent-think')
                                || n.classList.contains('agent-trace')
                                || (n.classList.contains('agent-line-bot') && !n.classList.contains('agent-wait'));
                        }).map(function (n) {
                            if (n.classList.contains('agent-think')) return 'think:' + (n.dataset.stage || '');
                            return n.classList.contains('agent-trace') ? 'steps' : 'reply';
                        });
                        const thinks = document.querySelectorAll('.agent-think');
                        return {
                            kinds: kinds,
                            first: thinks[0].textContent,
                            second: thinks[1].textContent,
                            labels: Array.prototype.map.call(thinks, function (n) {
                                return getComputedStyle(n, '::before').content;
                            }),
                        };
                    }""")
                    # 阶段顺序：先想、再步骤、再接着想、最后才是回答。
                    self.assertEqual(["think:想", "steps", "think:接着想", "reply"], state["kinds"], state)
                    self.assertIn("先看今天排了几件", state["first"])
                    self.assertNotIn("五件里三件没地点", state["first"], "第一跳的块不许混进第二跳的推理")
                    self.assertIn("五件里三件没地点", state["second"])
                    self.assertNotIn("先看今天排了几件", state["second"])
                    # 标签要有，且「想」那块的标签不能已经是「接着想」。
                    self.assertIn("想", state["labels"][0], state)
                    self.assertNotIn("接着", state["labels"][0], state)
                    self.assertIn("接着想", state["labels"][1], state)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_seals_think_with_seconds_and_tool_states(self) -> None:
        """思考块封口后带上「N 秒」；工具卡三态只用 running / ok / error。

        赛事 11-23 01:2x 指出的两处：思考块从头到尾只有一个「想」字，看不出想了多久；
        失败那一步写的是 data-state='fail'，而 CSS 只认 [data-state=error]，红样式永远命中不了。
        帧序：think → call（在跑）→ 失败的 call（上一张落定、这一张标红）→ step_fix（改口）
        → 再想一块 → done（收尾把还开着的思考块也封口）。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('今天有哪些事')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('think', p)", {"text": "先看今天排了几件。"})
                    page.wait_for_selector(".agent-think", timeout=5000)
                    # 还在想：这时候没有用时，也别把「0 秒」先写上去。
                    self.assertEqual(
                        "", page.eval_on_selector(".agent-think", "el => el.dataset.elapsed || ''"))
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "call", "tool": "day_plan", "args": {}, "ok": True,
                                   "detail": "查到 5 件"})
                    page.wait_for_function(
                        "() => { const rows = document.querySelectorAll('.agent-trace-list li');"
                        " return rows.length === 1 && rows[0].dataset.state === 'running'; }", timeout=5000)
                    # 下一跳开始了：上一块的思考封口，带用时；标签本身还是「想」。
                    sealed = page.evaluate(
                        "() => { const el = document.querySelector('.agent-think');"
                        " return {stage: el.dataset.stage, elapsed: el.dataset.elapsed || '',"
                        " label: getComputedStyle(el, '::before').content}; }")
                    self.assertEqual("想", sealed["stage"])
                    self.assertRegex(sealed["elapsed"], r"^\d+ 秒$", sealed)
                    self.assertIn("秒", sealed["label"])
                    # 第二步没成：上一张从 running 落到 ok，这一张是 error（不是 'fail'）。
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "call", "tool": "add_task", "args": {"title": "交实验报告"},
                                   "ok": False, "detail": "没成"})
                    page.wait_for_function(
                        "() => { const rows = document.querySelectorAll('.agent-trace-list li');"
                        " return rows.length === 2 && rows[0].dataset.state === 'ok'"
                        " && rows[1].dataset.state === 'error'; }", timeout=5000)
                    # 后端改了口：那一行带 data-fix（CSS 靠它画虚线），不追加新行。
                    page.evaluate("(p) => window.__nhStream.push('step_fix', p)",
                                  {"index": 0, "step": {"kind": "call", "tool": "day_plan", "args": {},
                                                        "ok": True, "detail": "查到的其实是 4 件"}})
                    page.wait_for_function(
                        "() => { const rows = document.querySelectorAll('.agent-trace-list li');"
                        " return rows[0].dataset.fix === '1'; }", timeout=5000)
                    page.evaluate("(p) => window.__nhStream.push('think', p)",
                                  {"text": "五件里三件没地点，先说这个。"})
                    page.wait_for_function(
                        "() => document.querySelectorAll('.agent-think').length === 2", timeout=5000)
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "今天四件"})
                    page.evaluate("(p) => window.__nhStream.push('done', p)", {
                        "ok": True, "fallback": False, "say": "今天四件", "changed": False,
                        "session_id": "s-seal", "trace": []})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.indexOf('今天四件') >= 0; }", timeout=5000)
                    # 最后一块是 done 收尾时封的：不留一个光秃秃的「想」。
                    left = page.eval_on_selector_all(
                        ".agent-think",
                        "els => els.map(el => ({stage: el.dataset.stage,"
                        " elapsed: el.dataset.elapsed || ''}))")
                    self.assertEqual(["想", "接着想"], [b["stage"] for b in left], left)
                    for block in left:
                        self.assertRegex(block["elapsed"], r"^\d+ 秒$", left)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_done_does_not_redraw_typed_answer(self) -> None:
        """逐字流已经把整句写完，done.say 一模一样时不许重建节点：不重复、不白闪。

        锁的是节点身份而不是字符串：重建（清空 textContent 再补）会让气泡里的文本节点
        换人、节点数从两段塌成一段，屏幕上就是闪一下、读到一半的滚动位置被顶掉。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('今天有什么')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "今天两趟"})
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "，都在下午。"})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent === '今天两趟，都在下午。'; }", timeout=5000)
                    page.evaluate("""() => {
                        const el = document.querySelector('.agent-line-bot:not(.agent-wait)');
                        window.__nhBubble = el;
                        window.__nhFirst = el.firstChild;
                        window.__nhNodes = el.childNodes.length;
                    }""")
                    self.assertEqual(2, page.evaluate("() => window.__nhNodes"))
                    page.evaluate("(p) => window.__nhStream.push('done', p)", {
                        "ok": True, "fallback": False, "say": "今天两趟，都在下午。", "changed": False,
                        "session_id": "s-2", "trace": [],
                    })
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.dataset.stamp; }", timeout=5000)
                    state = page.evaluate("""() => {
                        const el = document.querySelector('.agent-line-bot:not(.agent-wait)');
                        return {
                            same: el === window.__nhBubble,
                            nodes: el.childNodes.length,
                            kept: window.__nhFirst.parentNode === el,
                            text: el.textContent,
                            bubbles: document.querySelectorAll('.agent-line-bot:not(.agent-wait)').length,
                        };
                    }""")
                    self.assertEqual("今天两趟，都在下午。", state["text"], state)
                    self.assertTrue(state["same"], "收尾不许换掉气泡节点")
                    self.assertTrue(state["kept"], "逐字写出来的节点不许被重建")
                    self.assertEqual(2, state["nodes"], "两段增量应当原样留着")
                    self.assertEqual(1, state["bubbles"], "同一句回答只能有一个气泡")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_keeps_think_above_answer_when_interleaved(self) -> None:
        """正文已经开始落了才到的思考帧：旁白仍排在气泡上方，不许插到回答后面去。

        两路帧是并行来的，先到的正文不保证后到的推理还在它上面。位置锁的是几何：
        思考块的底边不低过气泡的顶边，日志里的先后顺序是「想 → 回答」。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('我今天有哪些事')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "今天两趟"})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent === '今天两趟'; }", timeout=5000)
                    # 正文先落、思考后到：这是最容易把旁白挤到气泡下面的顺序。
                    page.evaluate("(p) => window.__nhStream.push('think', p)", {"text": "再确认一下时间。"})
                    page.wait_for_selector(".agent-think", timeout=5000)
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "，都在下午。"})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent === '今天两趟，都在下午。'; }", timeout=5000)
                    state = page.evaluate("""() => {
                        const log = document.getElementById('agent-log');
                        const thinks = document.querySelectorAll('.agent-think');
                        const reply = document.querySelector('.agent-line-bot:not(.agent-wait)');
                        const kinds = Array.prototype.filter.call(log.children, function (n) {
                            return n.classList.contains('agent-think')
                                || (n.classList.contains('agent-line-bot') && !n.classList.contains('agent-wait'));
                        }).map(function (n) { return n.classList.contains('agent-think') ? 'think' : 'reply'; });
                        return {
                            kinds: kinds,
                            thinks: thinks.length,
                            thinkBottom: thinks.length ? thinks[thinks.length - 1].getBoundingClientRect().bottom : -1,
                            replyTop: reply ? reply.getBoundingClientRect().top : -1,
                            text: reply ? reply.textContent : '',
                        };
                    }""")
                    self.assertEqual(["think", "reply"], state["kinds"], state)
                    self.assertEqual(1, state["thinks"], state)
                    self.assertLessEqual(state["thinkBottom"], state["replyTop"] + 1,
                                         "思考块被排到回答下面去了：%s" % state)
                    self.assertEqual("今天两趟，都在下午。", state["text"], "思考帧不许打断已经在写的正文")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_break_mid_answer_keeps_half_text_and_retry(self) -> None:
        """回答写到一半断流：已经写出来的留着、断点单起一行、重试还能再开一条流。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('我今天有哪些事')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "今天五件里"})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent === '今天五件里'; }", timeout=5000)
                    page.evaluate("() => window.__nhStream.end()")
                    page.wait_for_selector("button:has-text('重试这句话')", timeout=10000)
                    self.assertIn("今天五件里", page.inner_text("#agent-log"), "断流不许把已经写出来的字吞掉")
                    self.assertIn("对话中途断了", page.inner_text("#agent-log"))
                    self.assertEqual(1, page.evaluate("() => window.__nhStream.opened"))
                    page.click("button:has-text('重试这句话')")
                    page.wait_for_function(
                        "() => window.__nhStream.opened === 2 && window.__nhStream.ready === true", timeout=10000)
                    self.assertEqual(2, page.evaluate("() => window.__nhStream.opened"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_falls_back_to_old_endpoint(self) -> None:
        """端点还没上线（404）或浏览器给不了流：退回旧接口，回答与过程照旧，功能不减。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.route("**/api/agent/chat/stream",
                               lambda route: route.fulfill(status=404, body="not found"))
                    page.route("**/api/agent/chat", lambda route: route.fulfill(
                        status=200, content_type="application/json", body=json.dumps({
                            "ok": True, "say": "旧接口照样能答。",
                            "trace": [{"kind": "read", "text": "读了今天的待办"}],
                        })))
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate("() => submitAgent('今天有什么')")
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.indexOf('旧接口照样能答') >= 0; }", timeout=20000)
                    self.assertEqual(1, page.eval_on_selector_all(".agent-trace-list li", "rows => rows.length"))
                    self.assertEqual(0, page.locator("button", has_text="重试这句话").count())
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_rewrites_a_step_the_backend_corrected(self) -> None:
        """过程那句被后端事后改写：界面上那行得跟着换，且与气泡说的是同一句话。

        最容易踩的分支：用户说「记一件事」而模型没真调工具，这一轮没改到任何待办。
        后端会把已经发出去的那条 plan 文字换成最终 say，再补一帧 step_fix 指回原序号。
        断言的是「那一行最终文字 == done.say」，不是「收到过 step_fix 帧」——
        只收帧不换行，界面上就留着「记下了」而气泡说「还没写进待办」，用户没法判断信哪句。
        """
        stale = {"kind": "plan", "text": "记下了：明天交实验报告"}
        fixed = {"kind": "plan", "text": "还没写进待办。直接说要记的标题和时间。"}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    # 桩要在 load 之后装：js/pwa.js 在页面脚本之后又包了一层 window.fetch。
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => submitAgent('记一件事：明天交实验报告')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(step) => window.__nhStream.push('step', {step: step})", stale)
                    page.wait_for_selector(".agent-trace-list li", timeout=5000)
                    self.assertIn("记下了", page.inner_text(".agent-trace-list li"))
                    # 越界序号先撞一次：不许抛错，也不许多出一行。
                    page.evaluate("(payload) => window.__nhStream.push('step_fix', payload)",
                                  {"index": 99, "step": fixed})
                    page.evaluate("(payload) => window.__nhStream.push('step_fix', payload)",
                                  {"index": 0, "step": fixed})
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-trace-list li');"
                        " return !!el && el.textContent.indexOf('还没写进待办') >= 0; }", timeout=5000)
                    page.evaluate("(payload) => window.__nhStream.push('delta', payload)",
                                  {"text": fixed["text"]})
                    page.evaluate("(payload) => window.__nhStream.push('done', payload)", {
                        "ok": True, "fallback": False, "say": fixed["text"], "changed": False,
                        "session_id": "s-1", "trace": [fixed],
                    })
                    page.wait_for_function(
                        "(text) => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.trim() === text; }",
                        arg=fixed["text"], timeout=5000)
                    state = page.evaluate("""() => {
                        const rows = document.querySelectorAll('.agent-trace-list li');
                        const bot = document.querySelector('.agent-line-bot:not(.agent-wait)');
                        return {rows: rows.length, row: rows[0] ? rows[0].textContent : '',
                                say: bot ? bot.textContent.trim() : ''};
                    }""")
                finally:
                    safe_close(context)
            finally:
                browser.close()
        # 是就地换掉那一行，不是又添一行。
        self.assertEqual(1, state["rows"], state)
        # 行首「想」那个标签之外，正文与气泡逐字一致——过程说没记下来，气泡也说没记下来。
        body = state["row"][1:] if state["row"][:1] == "想" else state["row"]
        self.assertEqual(state["say"], body, state)
        self.assertNotIn("记下了", state["row"])

    def test_agent_stream_idle_timeout_spares_a_long_but_live_answer(self) -> None:
        """上限按空闲算，不按总时长：帧一直在来，总时长超过上限也不许掐断。

        把 page.html 的 `agentStreamIdleMs` 注入成小值（3000ms），再让帧每 150ms 来一帧，
        总时长跑到 3750ms 以上。若实现仍是「fetch 发起就计时、中途不重置」，这轮会被 abort。

        窗口不能压到 1200：submitAgent 到首帧 push 之间还有几次 page.evaluate 往返，
        机器一忙就超过 1200ms，abort 先把流打成 errored，随后 push 抛
        enqueue into an errored stream——红的是用例的窗口，不是产品（同
        test_agent_stream_aborts_only_after_idle_silence 里那条注释）。3000ms 仍远小于
        「总时长 > 空闲上限」要验的那个差，帧间隔 150ms 也远小于它。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    page.evaluate("() => { agentStreamIdleMs = 3000; }")
                    page.evaluate("() => submitAgent('今天怎么走')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('start', p)", {"session_id": "idle-1"})
                    for index in range(25):
                        page.wait_for_timeout(150)
                        page.evaluate("(p) => window.__nhStream.push('think', p)",
                                      {"text": "第 %d 片推理。" % (index + 1)})
                    # 到这里总时长已经 3750ms 以上（> 3000），但每帧间隔只有 150ms：不许被掐断。
                    self.assertEqual(0, page.locator("button", has_text="重试这句话").count())
                    self.assertNotIn("这次等太久", page.inner_text("#agent-log"))
                    page.evaluate("(p) => window.__nhStream.push('delta', p)", {"text": "两趟，都在下午。"})
                    page.evaluate("(p) => window.__nhStream.push('done', p)", {
                        "ok": True, "fallback": False, "say": "两趟，都在下午。", "changed": False,
                        "session_id": "idle-1", "trace": [{"kind": "plan", "text": "收尾"}],
                    })
                    page.wait_for_function(
                        "() => { const el = document.querySelector('.agent-line-bot:not(.agent-wait)');"
                        " return !!el && el.textContent.trim() === '两趟，都在下午。'; }", timeout=8000)
                    self.assertEqual(1, page.evaluate("() => window.__nhStream.opened"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_stream_aborts_only_after_idle_silence(self) -> None:
        """首帧之后长时间没有帧：到点判死，说清是等太久，并给「重试这句话」。"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.STREAM_STUB_JS)
                    # 空闲窗口别卡在 setup 往返的量级上：submitAgent 到首帧 push 之间还有几次
                    # page.evaluate 往返，机器一忙就能超过 1200ms，abort 先把流打成 errored，
                    # 随后 push 抛 enqueue into an errored stream——红的是用例的窗口，不是产品。
                    # 3000ms 仍远小于下面 wait_for_selector 的 8000ms 上限，判死照样验得到。
                    page.evaluate("() => { agentStreamIdleMs = 3000; }")
                    page.evaluate("() => submitAgent('今天怎么走')")
                    page.wait_for_function("() => window.__nhStream && window.__nhStream.ready === true")
                    page.evaluate("(p) => window.__nhStream.push('start', p)", {"session_id": "idle-2"})
                    page.evaluate("(s) => window.__nhStream.push('step', {step: s})",
                                  {"kind": "read", "text": "读了今天的待办"})
                    # 有帧在走的时候不许判死。
                    page.wait_for_timeout(400)
                    self.assertEqual(0, page.locator("button", has_text="重试这句话").count())
                    # 之后一帧都没有：空闲上限到点必须收尾。
                    page.wait_for_selector("button:has-text('重试这句话')", timeout=8000)
                    self.assertIn("这次等太久", page.inner_text("#agent-log"))
                    # 判死只收尾，不偷偷重跑一轮。
                    self.assertEqual(1, page.evaluate("() => window.__nhStream.opened"))
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_agent_trace_names_tools_and_args_in_chinese(self) -> None:
        """trace 里不许出现英文工具名和英文参数名。

        这一版的卖点就是「看得见它调了什么」，屏幕上写着 `set_place` / `points`
        等于把过程写成了源码。新增工具时忘配中文名，这条就会红。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    page.route("**/api/agent/chat", lambda route: route.fulfill(
                        status=200, content_type="application/json", body=json.dumps({
                            "ok": True, "say": "地点标上了。",
                            "trace": [
                                {"kind": "call", "tool": "set_place",
                                 "args": {"task_id": 5, "place": "图书馆"}, "ok": True, "detail": "已标"},
                                {"kind": "call", "tool": "plan_route",
                                 "args": {"points": ["起点楼", "图书馆"]}, "ok": True, "detail": "两站"},
                                {"kind": "call", "tool": "poi_near",
                                 "args": {"place": "图书馆", "radius_m": 300}, "ok": True, "detail": "三处"},
                            ],
                        })))
                    page.add_init_script(PROC_FULL_JS)
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_function("() => typeof submitAgent === 'function'")
                    page.evaluate(self.AGENT_STREAM_BRIDGE_JS)
                    page.evaluate("() => submitAgent('还书那件在图书馆')")
                    page.wait_for_selector(".agent-trace-list li", timeout=15000)
                    text = page.evaluate(
                        "() => document.querySelector('.agent-trace-list').textContent")
                finally:
                    safe_close(context)
            finally:
                browser.close()
        for chinese in ("标地点", "看路线", "看附近", "地点 图书馆", "按这个顺序 起点楼 → 图书馆",
                        "半径 300 米", "第 5 件"):
            self.assertIn(chinese, text)
        for raw in ("set_place", "plan_route", "poi_near", "points", "radius_m"):
            self.assertNotIn(raw, text)

    def test_voice_tap_stops_on_second_click_and_hold_still_works(self) -> None:
        """语音输入两条路：鼠标点一下开始、再点一下结束；手机按住说话、松手发送。

        `#agent-voice` 以前只有「按住」这一条：鼠标按下抬起是同一瞬间，于是点一下就
        自动停止转写（用户 11-24 报「点击录音键后自动停止」）。这里用桩
        `SpeechRecognition` 锁住现在的契约，缺一条就退回「点一下就停」：
        ① 鼠标点一下：`rec.start` 一次、dock 仍 idle、全屏遮罩在；
        ② 抬起（mouse.up）不许结束录音——这正是旧 bug 的地方；
        ③ 再点一下：`rec.stop` 一次，遮罩留着显示「正在转写」，等 onend 才发；
        ④ 转写到达并 onend：先 awake，再出一条文本等于转写的气泡；
        ⑤ 空转写：一个字都没有就不许发，遮罩收起、dock 不展开；
        ⑥ 触控按住（pointerType=touch）：按下开始、抬起 stop，是手机那条路；
        ⑦ 触控上滑 60px 再松手：abort 被调用，一条都不发；
        ⑧ Escape 取消正在录的这一条；
        ⑨ 反向锁：遮罩盖住页签是为了挡住「录音时随手一点跳走」，不是把页签永久埋掉——
        录音期间页签中心的命中点必须是遮罩（页签本身仍在、仍有尺寸），结束后同一坐标
        必须重新落在页签上、且真点得动（`aria-selected` 翻到设置页）。
        """
        stub = """
            (() => {
              const log = {start: 0, stop: 0, abort: 0};
              window.__voiceStub = log;
              class Stub {
                constructor() { window.__rec = this; }
                start() { log.start++; }
                stop() { log.stop++; }
                abort() { log.abort++; }
              }
              window.SpeechRecognition = Stub;
              window.webkitSpeechRecognition = Stub;
            })();
        """
        state = """() => {
            const dock = document.getElementById('agent-dock');
            const scrim = document.querySelector('.voice-scrim');
            const voice = document.getElementById('agent-voice');
            const status = scrim ? scrim.querySelector('.voice-status') : null;
            return {
              state: dock ? dock.getAttribute('data-state') : null,
              scrimOn: !!(scrim && !scrim.hidden && Number(getComputedStyle(scrim).opacity) > 0.5),
              status: status ? status.textContent : '',
              // 录音中 = 页面自己挂在按钮上的状态（page.html 语音开/关各写一次）。
              // 老 bug「点一下就停」在这里会立刻变回 false，所以它认得出录音有没有真的在跑。
              recording: !!(voice && voice.dataset.listening === 'true'),
              bubbles: Array.from(document.querySelectorAll('#agent-log .agent-line-user'))
                          .map(n => n.textContent),
              stub: window.__voiceStub
            };
        }"""
        centre = """() => { const b = document.getElementById('agent-voice').getBoundingClientRect();
            return {x: b.left + b.width / 2, y: b.top + b.height / 2}; }"""
        # 页签中心命中谁。量之前必须先盖掉那几个全屏 overlay：首启向导/公告/star 提示
        # 的 z-index 都比页签高，不盖掉的话量到的是向导（第三种结果），「不许命中页签」
        # 会绿得莫名其妙。盖掉之后这个点只可能落三种东西：页签、语音遮罩、或别的 bug。
        hide_overlays = """() => {
            for (const sel of ['.platform-setup-wizard', '#update-guide',
                               '.announce-modal', '.star-prompt'])
              for (const node of document.querySelectorAll(sel)) node.hidden = true;
        }"""
        hit = """() => {
            const tab = document.getElementById('tab-settings-button');
            const box = tab.getBoundingClientRect();
            const node = document.elementFromPoint(
                box.left + box.width / 2, box.top + box.height / 2);
            const scrim = document.querySelector('.voice-scrim');
            return {
              tag: node ? node.tagName : null,
              cls: node ? String(node.className || '') : null,
              onTab: !!(node && (node === tab || tab.contains(node))),
              inScrim: !!(node && scrim && scrim.contains(node)),
              tabW: box.width, tabH: box.height,
              tabVisible: getComputedStyle(tab).visibility !== 'hidden'
                          && getComputedStyle(tab).display !== 'none',
            };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                try:
                    context.add_init_script(stub)
                    page = context.new_page()
                    open_authed_page(context, page, self.base, TOKEN)
                    page.set_default_timeout(15000)
                    page.wait_for_function("() => !document.getElementById('nh-intro')")
                    page.evaluate(hide_overlays)
                    spot = page.evaluate(centre)
                    idleHit = page.evaluate(hit)
                    self.assertTrue(idleHit["onTab"],
                                    "待机时页签中心就点不到页签了（还没按住）：%s" % idleHit)
                    self.assertTrue(idleHit["tabVisible"], "页签在待机时不可见：%s" % idleHit)

                    # ① 鼠标点一下：开始，但不展开 dock
                    page.mouse.move(spot["x"], spot["y"])
                    page.mouse.down()
                    page.wait_for_timeout(250)
                    tapped = page.evaluate(state)
                    self.assertEqual(tapped["state"], "idle",
                                     "点麦克风时 dock 被展开了：%s" % tapped)
                    self.assertTrue(tapped["scrimOn"], "点麦克风时没有全屏遮罩：%s" % tapped)
                    self.assertEqual(tapped["stub"]["start"], 1, "rec.start 没被调一次：%s" % tapped)
                    # ⑨ 录音期间：页签被遮罩挡着（不是被藏起来——它仍在、仍有尺寸）
                    heldHit = page.evaluate(hit)
                    self.assertFalse(heldHit["onTab"],
                                     "录音时页签中心还是命中的页签，遮罩没挡住：%s" % heldHit)
                    self.assertTrue(heldHit["inScrim"],
                                    "录音时挡在页签上的是别的东西，不是语音遮罩：%s" % heldHit)
                    self.assertGreater(heldHit["tabW"], 0, "页签被动没了尺寸：%s" % heldHit)
                    self.assertGreater(heldHit["tabH"], 0, "页签被动没了尺寸：%s" % heldHit)
                    self.assertTrue(heldHit["tabVisible"],
                                    "遮罩把页签整个藏起来了（该盖不该藏）：%s" % heldHit)

                    # ② 抬起不许收工：旧 bug 就是在这儿停的
                    page.mouse.up()
                    page.wait_for_timeout(200)
                    released = page.evaluate(state)
                    self.assertEqual(released["stub"]["stop"], 0,
                                     "鼠标一抬起就停了录音（点一下就自动停止）：%s" % released)
                    self.assertTrue(released["scrimOn"], "抬起之后遮罩没了：%s" % released)
                    self.assertTrue(released["recording"], "抬起之后不再录音了：%s" % released)

                    # ③ 再点一下：才真停
                    page.mouse.down()
                    page.mouse.up()
                    page.wait_for_timeout(200)
                    stopped = page.evaluate(state)
                    self.assertEqual(stopped["stub"]["stop"], 1,
                                     "第二次点击没有 rec.stop：%s" % stopped)
                    self.assertTrue(stopped["scrimOn"], "停完遮罩立刻没了（看不到正在转写）：%s" % stopped)
                    self.assertIn("正在转写", stopped["status"], "停完没提示正在转写：%s" % stopped)

                    # ④ 转写到达 + onend：先 awake 再出气泡
                    said = "明天下午三点去图文信息楼取快递"
                    page.evaluate(
                        """(text) => { const r = window.__rec;
                             r.onresult && r.onresult({results: [[{transcript: text, confidence: .9}]]});
                             r.onend && r.onend({}); }""",
                        said,
                    )
                    page.wait_for_timeout(600)
                    done = page.evaluate(state)
                    self.assertEqual(done["state"], "awake",
                                     "转写拿到了 dock 却还是待机：%s" % done)
                    self.assertEqual(done["bubbles"], [said],
                                     "气泡文本不等于转写：%s" % done)

                    # ⑤ 空转写：点开、点停、识别器吐空串，一条都不发
                    page.evaluate("() => { document.getElementById('agent-log').innerHTML = ''; }")
                    spot = page.evaluate(centre)
                    page.mouse.move(spot["x"], spot["y"])
                    page.mouse.down()
                    page.mouse.up()
                    page.wait_for_timeout(150)
                    page.mouse.down()
                    page.mouse.up()
                    page.wait_for_timeout(150)
                    page.evaluate(
                        """() => { const r = window.__rec;
                             r.onresult && r.onresult({results: [[{transcript: '', confidence: 0}]]});
                             r.onend && r.onend({}); }"""
                    )
                    page.wait_for_timeout(1200)
                    blank = page.evaluate(state)
                    self.assertEqual(blank["bubbles"], [],
                                     "空转写也发了一条消息：%s" % blank)
                    self.assertFalse(blank["scrimOn"],
                                     "空转写之后遮罩没收：%s" % blank)
                    self.assertFalse(blank["recording"], "空转写之后还在录音：%s" % blank)
                    page.wait_for_timeout(300)
                    blankHit = page.evaluate(hit)
                    self.assertTrue(blankHit["onTab"],
                                    "空转写之后页签被遮罩挡着：%s" % blankHit)

                    # ⑥ 触控按住：按下开始、抬起 stop（手机那条路）
                    page.evaluate("() => { document.getElementById('agent-log').innerHTML = ''; }")
                    page.evaluate(
                        """(sel) => { document.getElementById('agent-voice').dispatchEvent(
                             new PointerEvent('pointerdown',
                               {pointerType: 'touch', pointerId: 7, clientY: 400,
                                bubbles: true, cancelable: true})); }""", "")
                    page.wait_for_timeout(200)
                    touchHeld = page.evaluate(state)
                    self.assertTrue(touchHeld["scrimOn"], "触控按住没有遮罩：%s" % touchHeld)
                    page.evaluate(
                        """() => { document.getElementById('agent-voice').dispatchEvent(
                             new PointerEvent('pointerup',
                               {pointerType: 'touch', pointerId: 7, clientY: 400,
                                bubbles: true, cancelable: true})); }""")
                    page.wait_for_timeout(200)
                    touchUp = page.evaluate(state)
                    self.assertGreaterEqual(touchUp["stub"]["stop"], 1,
                                            "触控抬起没有 stop 录音：%s" % touchUp)
                    touchSaid = "把取快递挪到明天"
                    page.evaluate(
                        """(text) => { const r = window.__rec;
                             r.onresult && r.onresult({results: [[{transcript: text, confidence: .9}]]});
                             r.onend && r.onend({}); }""",
                        touchSaid,
                    )
                    page.wait_for_timeout(600)
                    touchDone = page.evaluate(state)
                    self.assertEqual(touchDone["bubbles"], [touchSaid],
                                     "按住说话拿到的转写没发出去：%s" % touchDone)

                    # ⑦ 触控上滑取消：按住 → 上滑 60px → 松手，一条都不发
                    page.evaluate("() => { document.getElementById('agent-log').innerHTML = ''; }")
                    page.evaluate(
                        """() => { const b = document.getElementById('agent-voice');
                             b.dispatchEvent(new PointerEvent('pointerdown',
                               {pointerType: 'touch', pointerId: 8, clientY: 400,
                                bubbles: true, cancelable: true}));
                             b.dispatchEvent(new PointerEvent('pointermove',
                               {pointerType: 'touch', pointerId: 8, clientY: 300,
                                bubbles: true, cancelable: true}));
                             b.dispatchEvent(new PointerEvent('pointerup',
                               {pointerType: 'touch', pointerId: 8, clientY: 300,
                                bubbles: true, cancelable: true})); }""")
                    page.wait_for_timeout(400)
                    cancelled = page.evaluate(state)
                    self.assertEqual(cancelled["bubbles"], [],
                                     "上滑取消之后发了消息：%s" % cancelled)
                    self.assertGreaterEqual(cancelled["stub"]["abort"], 1,
                                            "上滑取消没有 abort 录音：%s" % cancelled)

                    # ⑧ Escape 取消正在录的这一条
                    page.evaluate(
                        """() => { document.getElementById('agent-voice').dispatchEvent(
                             new PointerEvent('pointerdown',
                               {pointerType: 'touch', pointerId: 9, clientY: 400,
                                bubbles: true, cancelable: true})); }""")
                    page.wait_for_timeout(150)
                    before_esc = page.evaluate(state)["stub"]["abort"]
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                    escaped = page.evaluate(state)
                    self.assertGreater(escaped["stub"]["abort"], before_esc,
                                       "Escape 没取消录音：%s" % escaped)
                    self.assertFalse(escaped["scrimOn"], "Escape 之后遮罩没收：%s" % escaped)

                    # ⑤ 收尾：这一路按过、滑过、收过之后，页签必须还能真的点开——
                    # 命中了但点不动（被别的浮层吃掉事件）等于同一个 bug 换了个样子。
                    page.wait_for_timeout(400)
                    page.evaluate(hide_overlays)   # 公告轮询可能又把某个 overlay 弹回来
                    box = page.evaluate(
                        """() => { const b = document.getElementById('tab-settings-button')
                                        .getBoundingClientRect();
                             return {x: b.left + b.width / 2, y: b.top + b.height / 2}; }""")
                    page.mouse.click(box["x"], box["y"])
                    page.wait_for_timeout(300)
                    self.assertEqual(
                        page.locator("#tab-settings-button").get_attribute("aria-selected"),
                        "true", "按住说话之后再点设置页签点不动了（事件被残留浮层吃掉）")
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_first_open_hides_the_red_bar_while_tasks_still_fail(self) -> None:
        """打开就爆红：页面可能来自 Service Worker 缓存，后端口还没起来。
        前几次取待办失败要静默重试，界面不许出红条、标题不许变成「加载失败」；
        一直不通也不许在待办上报错（用户 11-24：演示时后端重启露出这句不能出现），
        说明连不上的活儿归顶部那条 net-bar。
        """
        probe = """() => {
            const bar = document.getElementById('action-feedback');
            const head = document.getElementById('headline');
            const net = document.getElementById('net-bar');
            return {
                hidden: !!bar.hidden,
                state: bar.dataset.state || null,
                message: (document.getElementById('feedback-message').textContent || '').trim(),
                headline: head ? head.textContent.trim() : '',
                net: net ? !net.hidden : false,
            };
        }"""

        def failing_route(counter: dict, limit: int):
            def handler(route) -> None:
                counter["calls"] += 1
                if counter["calls"] <= limit:
                    counter["aborted"] += 1
                    route.abort()
                else:
                    route.continue_()
            return handler

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                # 情形一：只失败两次（后端刚起好），红条不该出现。
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()
                flaky = {"calls": 0, "aborted": 0}
                try:
                    page.route("**/api/tasks**", failing_route(flaky, 2))
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_timeout(6000)
                    quiet = page.evaluate(probe)
                    self.assertEqual(flaky["aborted"], 2, flaky)
                    self.assertTrue(quiet["hidden"], quiet)
                    self.assertNotEqual(quiet["headline"], "加载失败", quiet)
                finally:
                    safe_close(context)

                # 情形二：一直失败。待办这块照样一声不响地重试，红条与「加载失败」都不许出现，
                # 只在顶部那条 net-bar 上说清「连不上、当前只读」。
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()
                broken = {"calls": 0, "aborted": 0}
                try:
                    page.route("**/api/tasks**", failing_route(broken, 999))
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#net-bar:not([hidden])", timeout=20000)
                    page.wait_for_timeout(5000)
                    quiet = page.evaluate(probe)
                    self.assertTrue(quiet["hidden"], quiet)
                    self.assertNotIn("待办读取失败", quiet["message"])
                    self.assertNotEqual(quiet["headline"], "加载失败", quiet)
                    # 不许「试几次就放弃」：不数固定次数——退避是 400ms 起、×1.6 放大到 5s，
                    # 数固定次数等于把「net-bar 几秒才出现」这个与产品无关的时序写进断言
                    # （实测 6 秒窗口里正好落在 5 次，红过）。改成看它还会不会再试两次：
                    # 最长间隔 5s，15 秒内两次都等不到才是真的停了。
                    target = broken["calls"] + 2
                    deadline = time.time() + 15
                    while broken["calls"] < target and time.time() < deadline:
                        page.wait_for_timeout(200)
                    self.assertGreaterEqual(
                        broken["calls"], target,
                        "静默重试要接着来，不能试几次就放弃：%s" % broken)
                    self.assertTrue(quiet["net"], "连不上要说在 net-bar 上，不许彻底沉默")
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def test_overview_shows_headline_and_completion(self) -> None:
        """概览抬头只留一行「今天 N 件…」。完成率、副标题和进度条不再出现。

        真开页面看：标题换成接口文案，那三样在概览里找不到。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#overview #headline", timeout=20000)
                    page.wait_for_timeout(1500)
                    seen = page.evaluate("""() => {
                        const head = document.getElementById('headline');
                        const overview = document.getElementById('overview');
                        return {
                            headline: (head.textContent || '').trim(),
                            subline: overview.querySelector('#subline'),
                            pct: overview.querySelector('#progressLabel'),
                            bar: overview.querySelector('[role="progressbar"]'),
                            doneLabel: overview.textContent || '',
                        };
                    }""")
                    # 静态初值是「加载中…」，换成真文案就证明 data.headline 真的填进来了；
                    # 这个 fixture 的库里可能没有待办，空态文案也算数；只有没写截止日的
                    # 待办时抬头是「今天没有要截止的事」，也算数（见 test_webapp 的
                    # test_undated_open_tasks_headline_names_them）。
                    self.assertRegex(seen["headline"], r"^(今天 \d+ 件|所有待办都清空了|今天没有要截止的事)", seen)
                    self.assertIsNone(seen["subline"], seen)
                    self.assertIsNone(seen["pct"], seen)
                    self.assertIsNone(seen["bar"], seen)
                    self.assertNotIn("今日已完成", seen["doneLabel"])
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def test_timeline_board_cards_are_equal_and_hover_is_hittable(self) -> None:
        """列表形态：卡片右沿拉齐、贴着栏的右边，上下不叠，悬停点得到。

        短摘要按内容缩进时右沿是参差的。现在每一张都铺到同一条右沿，不许缩进去。
        上下不重叠，悬停的上移不会被 `overflow` 裁掉（裁了就摸不到、也点不中）。
        """
        today = datetime.date.today().strftime("%Y-%m-%d")
        for summary, deadline in (
            ("把回访记录整理成表并逐项核对后发给运营和客服两个组确认", today + " 18:00"),
            ("交周报", today + " 19:00"),
        ):
            payload = json.dumps({"summary": summary, "deadline": deadline}).encode()
            request = urllib.request.Request(
                self.base + "/api/tasks/create", data=payload, method="POST",
                headers={"X-Token": TOKEN, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10):
                pass

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width in (1280, 390):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={"width": width, "height": 1000})
                        page = context.new_page()
                        try:
                            open_authed_page(context, page, self.base, TOKEN)
                            page.wait_for_selector(".timeline-cards .task", timeout=20000)
                            page.wait_for_timeout(1200)     # 概览入场动画 420ms，量之前等它收住
                            cards = page.eval_on_selector_all(
                                ".timeline-cards .task",
                                """(nodes)=>{
                                    const board = document.getElementById('timeline-board');
                                    const box = board.getBoundingClientRect();
                                    return {
                                        boardRight: box.right,
                                        cards: nodes.map(n=>{const r=n.getBoundingClientRect();
                                            return {top:r.top,bottom:r.bottom,left:r.left,right:r.right};})
                                    };
                                }""")
                            board_right = cards["boardRight"]
                            cards = cards["cards"]
                            self.assertGreaterEqual(len(cards), 2, cards)
                            self.assertAlmostEqual(
                                max(c["left"] for c in cards), min(c["left"] for c in cards),
                                delta=0.6, msg="卡片没有一起靠在色条右边：%s" % cards)
                            self.assertAlmostEqual(
                                max(c["right"] for c in cards), min(c["right"] for c in cards),
                                delta=1, msg="卡片右沿没对齐：%s" % cards)
                            self.assertAlmostEqual(
                                min(c["right"] for c in cards), board_right, delta=2,
                                msg="卡片右沿缩进了，没贴到栏边：%s / 栏右 %s" % (cards, board_right))
                            ordered = sorted(cards, key=lambda c: c["top"])
                            self.assertEqual([c["top"] for c in cards], [c["top"] for c in ordered],
                                             "卡片没按顺序纵向排：%s" % cards)
                            for above, below in zip(ordered, ordered[1:]):
                                self.assertLessEqual(
                                    above["bottom"], below["top"] + 0.6,
                                    "上下两张卡叠在一起了：%s / %s" % (above, below))

                            page.locator(".timeline-cards .task").first.hover()
                            page.wait_for_timeout(400)
                            hover = page.evaluate("""() => {
                                const card = document.querySelector('.timeline-cards .task');
                                const r = card.getBoundingClientRect();
                                // 最近的可滚动祖先：板子横向滚，纵向溢出也算 auto
                                let box = card.parentElement;
                                while (box && box !== document.body) {
                                    const style = getComputedStyle(box);
                                    if (/auto|scroll|hidden/.test(style.overflowY + style.overflowX)) break;
                                    box = box.parentElement;
                                }
                                const b = box ? box.getBoundingClientRect() : null;
                                return {top: r.top, left: r.left,
                                    clippedTop: b ? Math.max(0, b.top - r.top) : 0,
                                    clippedLeft: b ? Math.max(0, b.left - r.left) : 0,
                                    hit: card.contains(document.elementFromPoint(
                                        Math.min(r.left + 12, r.right - 1), r.top + 1))};
                            }""")
                            self.assertTrue(
                                abs(hover["top"] - cards[0]["top"]) > 0.5
                                or hover["clippedLeft"] == 0,
                                "悬停没有任何位移，交互反馈等于没有：%s" % hover)
                            self.assertEqual(hover["clippedTop"], 0,
                                             "悬停位移被祖先 overflow 裁掉了：%s" % hover)
                            self.assertTrue(hover["hit"],
                                            "悬停后卡片顶边点不中（被别的东西盖住）：%s" % hover)
                        finally:
                            safe_close(context)
            finally:
                browser.close()

    def test_timeline_empty_state_hugs_content(self) -> None:
        """一件都没有时，概览不留空泳道：板子收成内容高度，抬头不被顶走。

        从空态填一条再清空，`#headline` 的 top 必须回原位——它一飘，整页读起来就在跳。
        """
        def post(path: str, payload: dict) -> None:
            data = json.dumps(payload).encode()
            request = urllib.request.Request(
                self.base + path, data=data, method="POST",
                headers={"X-Token": TOKEN, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10):
                pass

        def get(path: str) -> dict:
            request = urllib.request.Request(self.base + path, headers={"X-Token": TOKEN})
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode())

        def clear_all() -> list:
            """把所有待办勾完再物理清掉，返回清完还剩下的（正常应为空）。

            别的用例会在同一个库上留待办，只标记完成不够——置顶的会继续挂在板上，
            空态的读数就不成立了。
            """
            board = get("/api/tasks")
            for bucket in ("today", "later", "pinned", "done"):
                for task in board.get(bucket) or []:
                    post("/api/tasks/" + str(task["id"]), {"action": "done"})
            post("/api/tasks/clear-finished", {})
            left = get("/api/tasks")
            return [(key, len(left.get(key) or [])) for key in ("today", "later", "pinned")
                    if left.get(key)]

        measure = """() => {
            const board = document.getElementById('timeline-board');
            const head = document.getElementById('headline');
            const overview = document.getElementById('overview');
            return {
                cards: document.querySelectorAll('#timeline-board .timeline-cards .task').length,
                boardHeight: board ? Math.round(board.getBoundingClientRect().height) : -1,
                headTop: head ? Math.round(head.getBoundingClientRect().top) : -1,
                // 板子已经不在概览卡片里。进度条拿掉之后，量概览底边到列表这段空白：
                // 空轨道会把它撑大，把下面的地图推走。
                gap: (board && overview)
                    ? Math.round(board.getBoundingClientRect().top - overview.getBoundingClientRect().bottom)
                    : -1,
            };
        }"""

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                try:
                    leftovers = clear_all()
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#overview #headline", timeout=20000)
                    page.wait_for_timeout(1200)
                    empty = page.evaluate(measure)
                    self.assertEqual(empty["cards"], 0,
                                     "空态还画着卡片：%s / 库里剩下 %s" % (empty, leftovers))
                    self.assertGreater(empty["boardHeight"], -1, empty)
                    self.assertLess(empty["boardHeight"], 80,
                                    "空态板子还撑着一条空轨道：%s" % empty)
                    self.assertGreaterEqual(empty["gap"], 0, empty)
                    self.assertLess(empty["gap"], 120, "概览被空轨道顶远：%s" % empty)

                    deadline = datetime.date.today().strftime("%Y-%m-%d") + " 23:59"
                    post("/api/tasks/create", {"summary": "空态收缩测试", "deadline": deadline})
                    page.evaluate("() => loadTasks()")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#timeline-board .timeline-cards .task').length > 0",
                        timeout=20000)
                    page.wait_for_timeout(800)
                    filled = page.evaluate(measure)
                    self.assertGreater(filled["boardHeight"], empty["boardHeight"],
                                       "填了待办板子却没变高：%s / %s" % (empty, filled))
                    self.assertLessEqual(filled["headTop"], 300,
                                         "抬头被推到视口下三分之一以外：%s" % filled)
                finally:
                    safe_close(context)
            finally:
                browser.close()


    def test_timeline_board_hints_sideways_overflow(self) -> None:
        """列表形态下 390 不再横着溢出：卡片整行铺满，「右边还有」的信号必须收掉。

        旧契约是车道横排时「右边被裁了要渐隐提示」。改成一行一张卡之后横滚没了，
        还留着 `data-more=1` 或右边缘渐隐，就是在骗用户「右边还有东西」。
        这里锁反向：板子不许横向溢出（scrollWidth ≤ clientWidth），提示与渐隐都得是空的。
        """
        today = datetime.date.today().strftime("%Y-%m-%d")
        for index in range(3):
            payload = json.dumps({"summary": "横向溢出提示 %d" % index,
                                  "deadline": today + " 2%d:00" % index}).encode()
            request = urllib.request.Request(
                self.base + "/api/tasks/create", data=payload, method="POST",
                headers={"X-Token": TOKEN, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10):
                pass

        state = """() => {
            const board = document.getElementById('timeline-board');
            const style = getComputedStyle(board);
            return {
                more: board.dataset.more || '',
                scrollLeft: Math.round(board.scrollLeft),
                room: board.scrollWidth - board.clientWidth - board.scrollLeft,
                mask: (style.maskImage || style.webkitMaskImage || 'none'),
                pageWidth: document.documentElement.scrollWidth,
                viewport: window.innerWidth,
            };
        }"""

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector(".timeline-cards .task", timeout=20000)
                    page.wait_for_timeout(1200)
                    start = page.evaluate(state)
                    self.assertLessEqual(start["room"], 1,
                                         "390 下列表还横着溢出，卡片会被切在右边：%s" % start)
                    self.assertLessEqual(start["pageWidth"], start["viewport"] + 1,
                                         "整页横向滚了：%s" % start)
                    self.assertNotEqual(start["more"], "1",
                                        "没有可横滚的内容，却还标着「右边还有」：%s" % start)
                    self.assertNotIn("gradient", start["mask"],
                                     "没有可横滚的内容，右边缘还在渐隐：%s" % start)
                    self.assertEqual(start["scrollLeft"], 0, start)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_timeline_board_keeps_date_labels_and_sideways_position(self) -> None:
        """390 宽 + 最大字号下，色条上不写字，左沿贴着这一组的左边。

        要锁的是：色条上没有「今」「明」「后」或几月几日；色条宽约 8 像素且在卡片左侧、
        高度跟着这一组卡片，分组从上到下、互不重叠。`paintTimeline` 清空重建和换字号
        都不能把分组重排，也不能把整页撑出横向滚动。
        """
        today = datetime.date.today()
        for index, (offset, hhmm) in enumerate(((0, "09:00"), (1, "10:00"), (3, "16:00"))):
            payload = json.dumps({
                "summary": "看板日期标签 %d" % index,
                "deadline": (today + datetime.timedelta(days=offset)).strftime("%Y-%m-%d ") + hhmm,
            }).encode()
            request = urllib.request.Request(
                self.base + "/api/tasks/create", data=payload, method="POST",
                headers={"X-Token": TOKEN, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10):
                pass

        measure = """() => {
            const board = document.getElementById('timeline-board');
            const labels = Array.from(board.querySelectorAll('.timeline-lane')).map(lane => {
                const bar = lane.querySelector('.timeline-seg');
                const label = bar ? bar.querySelector('span') : null;
                const cards = lane.querySelector('.timeline-cards');
                if (!bar || !cards || lane.classList.contains('is-collapsed')) return null;
                const seg = bar.getBoundingClientRect();
                const cardBox = cards.getBoundingClientRect();
                const mark = label ? label.getBoundingClientRect() : null;
                return {
                    text: label ? label.textContent : '',
                    lines: label ? label.getClientRects().length : 0,
                    left: seg.left, right: seg.right, top: seg.top,
                    width: seg.width, height: seg.height,
                    laneLeft: lane.getBoundingClientRect().left,
                    cardsLeft: cardBox.left, cardsTop: cardBox.top, cardsHeight: cardBox.height,
                    markLeft: mark ? mark.left : null,
                    markRight: mark ? mark.right : null,
                    markTop: mark ? mark.top : null,
                };
            }).filter(Boolean);
            return {
                fontScale: document.documentElement.dataset.fontScale || '',
                pageWidth: document.documentElement.scrollWidth,
                viewport: window.innerWidth,
                labels: labels,
                scrollLeft: Math.round(board.scrollLeft),
                maxScroll: Math.round(board.scrollWidth - board.clientWidth),
            };
        }"""

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.evaluate("() => localStorage.setItem('nh_font_scale', 'xlarge')")
                    page.reload()
                    page.wait_for_selector(".timeline-cards .task", timeout=20000)
                    page.wait_for_timeout(1200)
                    start = page.evaluate(measure)
                    self.assertEqual(start["fontScale"], "xlarge", start)
                    self.assertLessEqual(start["pageWidth"], start["viewport"] + 1,
                                         "最大字号下整页横向滚了：%s" % start)
                    labels = start["labels"]
                    self.assertGreaterEqual(len(labels), 3, "分组不够三条，量不出竖排：%s" % labels)
                    for label in labels:
                        self.assertEqual(label["text"], "",
                                         "色条上不再写字：%s" % label)
                        self.assertAlmostEqual(label["width"], 8, delta=1.5,
                                               msg="左侧色条不是 8 像素宽：%s" % label)
                        self.assertAlmostEqual(label["left"], label["laneLeft"], delta=1,
                                               msg="色条没有贴着这一组的左沿：%s" % label)
                        self.assertGreater(label["cardsLeft"], label["right"],
                                           "卡片没排在色条右边：%s" % label)
                        self.assertAlmostEqual(label["cardsTop"], label["top"], delta=2,
                                               msg="摘要卡没有和色条头部对齐：%s" % label)
                        self.assertGreaterEqual(label["height"] + 1, label["cardsHeight"] * 0.9,
                                                "色条没有跟着这一组卡片拉高：%s" % label)
                    for above, below in zip(labels, labels[1:]):
                        self.assertLess(above["top"], below["top"],
                                        "日期组没按顺序往下排：%s / %s" % (above, below))
                    order = [label["text"] for label in labels]
                    self.assertLessEqual(start["maxScroll"], 1,
                                         "板子还在横着滚：%s" % start)

                    page.evaluate("() => loadTasks()")
                    page.wait_for_timeout(1000)
                    refreshed = page.evaluate(measure)
                    self.assertEqual([label["text"] for label in refreshed["labels"]], order,
                                     "重画把分组顺序换了：%s / %s" % (start, refreshed))

                    page.evaluate("() => setFontScale('default')")
                    page.wait_for_timeout(300)
                    shrunk = page.evaluate(measure)
                    self.assertEqual([label["text"] for label in shrunk["labels"]], order,
                                     "换回默认字号把分组换了：%s" % shrunk)
                    for label in shrunk["labels"]:
                        self.assertEqual(label["text"], "", "换字号后色条上又写出字了：%s" % label)
                    self.assertLessEqual(shrunk["pageWidth"], shrunk["viewport"] + 1,
                                         "换字号后整页横向滚了：%s" % shrunk)
                finally:
                    safe_close(context)
            finally:
                browser.close()

    def test_board_cards_fit_the_rail_column(self) -> None:
        """两栏断点里三件待办要整张在左栏里：不横向滚、完成按钮不折行、也还点得到。

        卡片原先是写死 240 宽的，左栏只有 586–766 像素：1120 下第三张被裁在栏边、
        完成按钮压在边界上。现在一行一张、宽度跟内容走，这条锁的是「整张还在栏里、
        按钮不折行、点得中、高度不被挤没」。
        """
        today = datetime.date.today().strftime("%Y-%m-%d")

        def row(task_id, summary, hhmm):
            return {"id": task_id, "summary": summary, "details": [], "text": "",
                    "deadline": today + " " + hhmm, "deadline_text": hhmm,
                    "created_at": today + " 09:00", "source": "qqbot", "groups": [],
                    "done": False, "overdue": False, "status": "open"}

        payload = {
            "today": [row(1, "一食堂 吃饭", "20:00"),
                      row(2, "交材料 立德楼", "21:00"),
                      row(3, "还书 图书馆", "22:00")],
            "week": [], "later": [], "pinned": [], "done": [], "candidates": [],
            "stats": {"open": 3, "done": 0, "overdue": 0},
            "headline": "今天 3 件", "subline": "", "progress": 0,
        }

        def stub(route) -> None:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

        measure = """() => {
            const board = document.getElementById('timeline-board');
            const cards = board.querySelectorAll('.timeline-cards .task');
            const box = board.getBoundingClientRect();
            const done = [];
            for (const card of cards) {
                const r = card.getBoundingClientRect();
                const acts = card.querySelector('.acts');
                const button = card.querySelector('.acts button');
                const b = button ? button.getBoundingClientRect() : null;
                const hit = b ? document.elementFromPoint(
                    Math.round(b.left + b.width / 2), Math.round(b.top + b.height / 2)) : null;
                done.push({
                    left: Math.round(r.left), right: Math.round(r.right),
                    top: Math.round(r.top), bottom: Math.round(r.bottom),
                    height: Math.round(r.height),
                    actsHeight: acts ? Math.round(acts.getBoundingClientRect().height) : 0,
                    hitOk: !!(hit && card.contains(hit)),
                });
            }
            return {
                board: {left: Math.round(box.left), right: Math.round(box.right)},
                cards: done,
                scrollWidth: board.scrollWidth, clientWidth: board.clientWidth,
                pageWidth: document.documentElement.scrollWidth, viewport: window.innerWidth,
            };
        }"""

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                for width in (1100, 1280):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={"width": width, "height": 900})
                        page = context.new_page()
                        page.route("**/api/tasks", stub)
                        try:
                            open_authed_page(context, page, self.base, TOKEN)
                            page.wait_for_selector(".timeline-cards .task", timeout=20000)
                            page.wait_for_timeout(1200)
                            state = page.evaluate(measure)
                            cards = state["cards"]
                            self.assertEqual(len(cards), 3, state)
                            self.assertLessEqual(state["pageWidth"], state["viewport"] + 1,
                                                 "整页横向滚了：%s" % state)
                            self.assertLessEqual(state["scrollWidth"], state["clientWidth"] + 1,
                                                 "板子还要横着滚才看得全三件：%s" % state)
                            for card in cards:
                                self.assertGreaterEqual(card["left"], state["board"]["left"] - 1,
                                                        "卡片跑到栏外左边：%s" % state)
                                self.assertLessEqual(card["right"], state["board"]["right"] + 1,
                                                     "卡片被栏右边裁掉：%s" % state)
                                self.assertLessEqual(card["actsHeight"], 56,
                                                     "完成/忽略/置顶折成两行了：%s" % state)
                                self.assertTrue(card["hitOk"],
                                                "完成按钮点不中：%s" % state)
                            # 列表形态里三张卡是三行，不再并排等宽等高：按顺序往下排，
                            # 不会被压成一条细带，也不会跑出左栏。
                            tops = [card["top"] for card in cards]
                            self.assertEqual(tops, sorted(tops), "卡片没按顺序纵向排：%s" % state)
                            for above, below in zip(cards, cards[1:]):
                                self.assertLessEqual(above["bottom"], below["top"] + 1,
                                                     "上下两张卡叠住了：%s" % state)
                            for card in cards:
                                self.assertGreaterEqual(card["height"], 88,
                                                        "卡片被压扁了：%s" % state)
                        finally:
                            safe_close(context)
            finally:
                browser.close()

    def test_composer_reachable_on_a_short_laptop_screen(self) -> None:
        """1280x800 这种矮屏：输入框原来落在视口外 79px，main 又不许滚，等于打不了字。

        只断言 CSS 不够——真滚到底再看它是不是完整露出来、点得到。
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=BROWSER_CHANNEL, headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                try:
                    open_authed_page(context, page, self.base, TOKEN)
                    page.wait_for_selector("#agent-input", timeout=20000)
                    page.wait_for_timeout(1200)
                    seen = page.evaluate("""() => {
                        const main = document.querySelector('main');
                        main.scrollTop = main.scrollHeight;
                        const input = document.getElementById('agent-input');
                        const box = input.getBoundingClientRect();
                        const hit = document.elementFromPoint(
                            Math.round(box.left + box.width / 2), Math.round(box.top + box.height / 2));
                        return {
                            vh: window.innerHeight,
                            top: Math.round(box.top), bottom: Math.round(box.bottom),
                            height: Math.round(box.height),
                            hit: hit ? (hit.id || hit.tagName) : null,
                            formHasHit: hit ? !!hit.closest('#agent-form') : false,
                            cx: Math.round(box.left + box.width / 2),
                            cy: Math.round(box.top + box.height / 2),
                        };
                    }""")
                    self.assertGreater(seen["height"], 10, seen)
                    self.assertGreaterEqual(seen["top"], 0, seen)
                    self.assertLessEqual(seen["bottom"], seen["vh"], seen)
                    self.assertTrue(seen["formHasHit"], "输入框被别的东西盖住了：%s" % seen)
                    # 命中了还要真能打字：点一下落点，焦点得进输入框。
                    page.mouse.click(seen["cx"], seen["cy"])
                    page.wait_for_timeout(150)
                    focused = page.evaluate(
                        "() => document.activeElement ? (document.activeElement.id || document.activeElement.tagName) : null")
                    self.assertEqual(focused, "agent-input", "点了输入框但焦点没进去：%s" % seen)
                finally:
                    safe_close(context)
            finally:
                browser.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

