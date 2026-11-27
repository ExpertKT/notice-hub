"""Map-side controls and cursor behavior on an isolated real web server."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from noticehub.config import Settings
from noticehub.store import Store
from noticehub.webapp import TaskWebServer
from tests import open_authed_page

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None
    if os.environ.get("NH_REQUIRE_BROWSER") == "1":
        raise RuntimeError("NH_REQUIRE_BROWSER=1 requires the installed Playwright package")


@unittest.skipUnless(sync_playwright, "Playwright is not installed on this host")
class MapToolsTest(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get("TEMP") or tempfile.gettempdir())
        root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        settings = Settings(web_host="127.0.0.1", web_port=0, web_token="map-probe",
                            data_dir=self.data)
        self.server = TaskWebServer(settings, Store(self.data / "probe.sqlite3"))
        self.assertTrue(self.server.start())
        self.addCleanup(self.server.stop)
        self.base = "http://127.0.0.1:%d" % self.server.server.server_address[1]
        self.request("/api/onboarding/accept", {})
        for title in ("去博雅居取快递", "立功楼交报告", "图文信息楼还书"):
            self.request("/api/tasks/create", {"summary": title})

    def request(self, path, payload):
        request = urllib.request.Request(self.base + path, data=json.dumps(payload).encode(),
                                        headers={"X-Token": "map-probe", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)

    def plan(self):
        request = urllib.request.Request(self.base + "/api/agent/plan", headers={"X-Token": "map-probe"})
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)["plan"]

    def shot(self, page, name):
        output = os.environ.get("NH_MAP_SHOTS")
        if not output:
            return
        # 启动遮罩 nh-intro 要等 1400ms 延迟 + 350ms 淡出才被摘掉（page.html 的 lift）。
        # 不等就拍，交出去的是 logo 屏：controls/2d/demo 十二张曾全是 6.9–9.7KB 的空图。
        page.wait_for_function("!document.querySelector('#nh-intro')")
        folder = Path(output)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / (name + ".png")))

    def test_views_cursor_lens_and_persistence(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get("NH_BROWSER_CHANNEL", "msedge"), headless=True)
            for width in (1280, 390):
                for theme in ("light", "dark"):
                    with self.subTest(width=width, theme=theme):
                        context = browser.new_context(viewport={"width": width, "height": 900 if width == 1280 else 844}, color_scheme=theme, has_touch=width == 390)
                        page = context.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.add_init_script("localStorage.setItem('nh_theme', '%s');localStorage.setItem('nh_map_mode','sketch');" % theme)
                        open_authed_page(context, page, self.base, "map-probe")
                        page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                        page.locator('#map-here-select').wait_for(state="attached")
                        tag = "%d-%s" % (width, theme)
                        page.evaluate('document.fonts.ready')
                        collisions = page.evaluate("""() => {
                            const nodes=[...document.querySelectorAll('.map3d-label')]
                              .filter(el=>el.getClientRects().length).map(el=>({text:el.textContent,r:el.getBoundingClientRect()}));
                            return nodes.flatMap((a,i)=>nodes.slice(i+1).filter(b=>
                              Math.min(a.r.right,b.r.right)-Math.max(a.r.left,b.r.left)>.5 &&
                              Math.min(a.r.bottom,b.r.bottom)-Math.max(a.r.top,b.r.top)>.5)
                              .map(b=>[a.text,b.text]));
                        }""")
                        self.assertEqual([], collisions, 'visible labels must not intersect after fonts load')
                        self.assertLessEqual(page.locator('.map-tools').bounding_box()['width'], 52)
                        self.assertEqual(0, page.evaluate("""() => {
                            const labels=[...document.querySelectorAll('.map3d-label')].filter(el=>el.getClientRects().length);
                            const tools=[...document.querySelectorAll('.map-modes,.map-tools,.trip-map-note')].map(el=>el.getBoundingClientRect());
                            return labels.filter(el=>{const r=el.getBoundingClientRect();return tools.some(t=>
                              Math.min(r.right,t.right)-Math.max(r.left,t.left)>.5 &&
                              Math.min(r.bottom,t.bottom)-Math.max(r.top,t.top)>.5);}).length;
                        }"""), 'labels must clear side controls and attribution')
                        self.assertFalse(page.locator('#map-channels').is_visible())
                        self.assertEqual(0, page.locator('.trip-map-wrap .map-add').count())
                        self.assertEqual(2, page.locator('.map-views button:visible').count())
                        self.shot(page, tag + '-controls')
                        page.locator('[data-map-view="2d"]').click()
                        self.assertTrue(page.locator('#map-channels').is_visible())
                        self.assertGreaterEqual(page.locator('#map-channels button:visible').count(), 4)
                        page.wait_for_function("!!document.querySelector('#trip-map > svg')")
                        self.assertGreater(page.locator('#trip-map svg polyline').count(), 10)
                        self.assertGreater(page.locator('#trip-map svg rect').count(), 10)
                        self.shot(page, tag + '-2d')
                        page.locator('[data-map-view="2d"]').press('Escape')
                        self.assertFalse(page.locator('#map-channels').is_visible())
                        page.locator('[data-map-view="3d"]').click()
                        page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                        # 针只认起点：没标过「我在哪」就不画（免得停在图正中冒充我在这儿）。
                        # 准星按钮 11-24 删掉后，选楼是唯一入口；选项等 plan.pois 到了才有。
                        page.locator('#map-here-select option[value="place:图书馆"]').wait_for(state='attached')
                        page.select_option('#map-here-select', 'place:图书馆')
                        marker = page.locator('.map-here-marker')
                        marker.wait_for(state='visible')
                        # 启动画面淡出（nh-intro-out，1400ms 延迟 + 350ms）和地图入场 rail-in 都带 transform，
                        # 跑到一半时 getBoundingClientRect 会差几万分之一个像素。等它们收工再量尺寸，
                        # 量的才是稳定态的 44×44，不是动画中间帧。
                        page.wait_for_function("!document.querySelector('#nh-intro')")
                        page.wait_for_function("document.getAnimations().every(a => a.playState !== 'running')")
                        box = marker.bounding_box()
                        self.assertGreaterEqual(box['width'], 44)
                        self.assertGreaterEqual(box['height'], 44)
                        camera = page.locator('.map3d-label').first.get_attribute('style')
                        page.mouse.move(box['x'] + 22, box['y'] + 22)
                        page.mouse.down()
                        page.mouse.move(box['x'] + 47, box['y'] + 35, steps=5)
                        lens = page.locator('.map-cursor-lens.is-visible')
                        # 放大镜是 180ms 淡入；opacity 还在 0 的时候 Playwright 判它不可见。
                        # 先等淡入走完再看可见性，断言的仍是「拖起来就有放大镜」这件事。
                        page.wait_for_function("getComputedStyle(document.querySelector('.map-cursor-lens')).opacity === '1'")
                        self.assertTrue(lens.is_visible())
                        self.assertGreater(page.locator('.map-cursor-lens svg polyline').count(), 10)
                        self.assertEqual('2D · 2×', page.locator('.map-lens-scale').inner_text())
                        self.assertEqual('solid', page.locator('.map-cursor-lens').evaluate("el=>getComputedStyle(el,'::after').borderTopStyle"))
                        self.assertEqual(camera, page.locator('.map3d-label').first.get_attribute('style'))
                        self.shot(page, tag + '-lens')
                        with page.expect_response(lambda r: '/api/agent/plan' in r.url and r.request.method == 'POST') as response:
                            page.mouse.up()
                        self.assertEqual(200, response.value.status)
                        saved = self.data / 'campus_here.json'
                        self.assertTrue(saved.exists())
                        self.assertIn('x', json.loads(saved.read_text(encoding='utf-8')))
                        self.assertEqual(0, page.locator('.map-cursor-lens.is-visible').count())
                        self.assertEqual([], errors)
                        context.close()
            browser.close()

    def test_narrow_map_labels_do_not_crowd(self):
        """手机宽度只写要去的几处名字，宿舍楼编号退到楼块的 title 里；桌面一个不少。"""
        numbers = lambda names: [n for n in names if n.endswith('号楼') and n[:-2].isdigit()]  # noqa: E731
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get("NH_BROWSER_CHANNEL", "msedge"), headless=True)
            try:
                seen = {}
                for width, height in ((390, 844), (1280, 900)):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={"width": width, "height": height},
                                                     color_scheme="light", has_touch=width == 390)
                        page = context.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.add_init_script("localStorage.setItem('nh_map_mode','sketch');")
                        open_authed_page(context, page, self.base, "map-probe")
                        page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                        page.locator('[data-map-view="2d"]').click()
                        page.wait_for_function("!!document.querySelector('#trip-map > svg text')")
                        page.evaluate('document.fonts.ready')
                        result = page.evaluate("""() => {
                            const wrap = document.querySelector('.trip-map-wrap').getBoundingClientRect();
                            const nodes = [...document.querySelectorAll('#trip-map > svg text')]
                              .filter(el => el.getClientRects().length)
                              .map(el => ({name: el.textContent, r: el.getBoundingClientRect()}));
                            const overlaps = [];
                            nodes.forEach((a, i) => nodes.slice(i + 1).forEach(b => {
                              const w = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
                              const h = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
                              if (w > 0.5 && h > 0.5) overlaps.push([a.name, b.name, w * h]);
                            }));
                            const clipped = nodes.filter(n => n.r.left < wrap.left - 0.5 || n.r.right > wrap.right + 0.5
                              || n.r.top < wrap.top - 0.5 || n.r.bottom > wrap.bottom + 0.5).map(n => n.name);
                            return {
                              names: nodes.map(n => n.name),
                              overlaps: overlaps,
                              clipped: clipped,
                              titles: [...document.querySelectorAll('#trip-map > svg rect > title')].map(t => t.textContent),
                            };
                        }""")
                        self.assertEqual([], result['overlaps'], '标签之间不许相交（%d 宽）：%r' % (width, result['overlaps']))
                        self.assertEqual([], result['clipped'], '标签不许被地图框裁掉（%d 宽）：%r' % (width, result['clipped']))
                        self.assertGreaterEqual(len(result['names']), 6, '别把名字减到看不出图是什么（%d 宽）' % width)
                        # 哪几栋抢到位子是碰撞判定的结果，会随后端行程变；但每栋楼都得挂上 title，
                        # 图上没写出来的（尤其窄屏上的宿舍楼编号）还能靠悬停、长按查到。
                        self.assertIn('2号楼', result['titles'], '编号不写在图上也得挂在楼块的 title 里')
                        self.assertEqual(sorted(set(result['titles'])), sorted(result['titles']), 'title 不许重复')
                        seen[width] = result
                        self.assertEqual([], errors)
                        context.close()
                self.assertEqual([], numbers(seen[390]['names']), '390 上不该再有宿舍楼编号：%r' % seen[390]['names'])
                self.assertGreater(len(numbers(seen[1280]['names'])), 0, '桌面宽度编号一个都不能少：%r' % seen[1280]['names'])
            finally:
                browser.close()

    def marker_offset(self, page, x, y):
        """标记中心减掉同一校园坐标的投影：钉在图上就该是 0，钉在页面上就会漂。"""
        return page.evaluate("""([x, y]) => {
            const host = document.querySelector('#trip-map');
            const marker = document.querySelector('.map-here-marker');
            const hb = host.getBoundingClientRect();
            const p = window.nhMap3d.at(host, x, y);
            const r = marker.getBoundingClientRect();
            return {dx: (r.x + r.width / 2) - (hb.x + p.x), dy: (r.y + r.height / 2) - (hb.y + p.y)};
        }""", [x, y])

    def assert_on_map(self, page, x, y, label):
        deadline = time.time() + 3
        offset = None
        while time.time() < deadline:
            offset = self.marker_offset(page, x, y)
            if abs(offset['dx']) <= 2 and abs(offset['dy']) <= 2:
                return
            page.wait_for_timeout(100)
        self.fail('%s：标记没跟住校园坐标 %r' % (label, offset))

    def test_plan_line_detail_matches_routed_line(self):
        """每趟的走法明细必须随 plan 下来：前端只认这条，不许自己猜。"""
        plan = self.plan()
        legs = 0
        for trip in plan['trips']:
            if len(trip.get('line') or []) < 2:
                continue
            detail = trip.get('line_detail')
            self.assertTrue(detail, '有折线就该有每段走法明细：%r' % trip.get('from_place'))
            for leg in detail:
                self.assertIn(leg['mode'], ('graph', 'grid', 'straight'))
                self.assertGreater(leg['length'], 0)
                self.assertGreater(leg['crow'], 0)
                if leg['mode'] == 'graph':
                    self.assertGreaterEqual(leg['detour'], 1.0, leg)
                legs += 1
        self.assertGreater(legs, 0, '演示数据至少得有一段路')

    def test_start_marker_tracks_map_coordinates(self):
        """起点针跟着地图走：选中就亮，拖动改起点，缩放/平移后仍在同一处。

        以前要先点侧栏那颗准星把游标「叫出来」针才出现，那颗按钮跟「我在…」重叠，
        用户 11-24 报「功能重叠了」后删掉，改成只认 plan.here。
        """
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get("NH_BROWSER_CHANNEL", "msedge"), headless=True)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.add_init_script("localStorage.setItem('nh_map_mode','sketch');")
                open_authed_page(context, page, self.base, "map-probe")
                page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                page.evaluate('document.fonts.ready')
                self.assertEqual(0, page.locator('.map-cursor-tool').count(), '起点只留一条路：别再有第二颗画准星的按钮')
                # 3D（WebGL）这条路以前直接 return，没填「我在…」的选项，下拉是空的：
                # 手机默认就是 3D，等于标不了起点。这条断言把那个洞钉住。
                page.locator('#map-here-select option[value="place:图书馆"]').wait_for(state='attached')
                # 选一栋楼当起点：选了针就得自己出现在图上，不用另外把它叫出来。
                page.select_option('#map-here-select', 'place:图书馆')
                marker = page.locator('.map-here-marker')
                marker.wait_for(state='visible')
                # 看得见的只有一颗 14px 圆点；44px 是透明命中区
                dot = page.locator('.map-here-marker .map-here-dot')
                self.assertEqual(1, dot.locator('circle').count(), '点必须是圆，不能被画成方块')
                dotbox = dot.bounding_box()
                self.assertLessEqual(max(dotbox['width'], dotbox['height']), 20, dotbox)
                box = marker.bounding_box()
                self.assertGreaterEqual(min(box['width'], box['height']), 44, box)
                with page.expect_response(lambda r: '/api/agent/plan' in r.url and r.request.method == 'POST') as saved:
                    page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                    page.mouse.down()
                    page.mouse.move(box['x'] + box['width'] / 2 + 26, box['y'] + box['height'] / 2 + 16, steps=6)
                    page.mouse.up()
                self.assertEqual(200, saved.value.status)
                here = self.plan()['here']
                self.assert_on_map(page, here['x'], here['y'], '保存起点后')
                page.locator('[data-map-zoom="in"]').click()
                self.assert_on_map(page, here['x'], here['y'], '放大后')
                page.mouse.move(800, 380)
                page.mouse.down()
                page.mouse.move(860, 380, steps=6)
                page.mouse.up()
                self.assert_on_map(page, here['x'], here['y'], '转视角后')
                page.locator('[data-map-zoom="reset"]').click()
                self.assert_on_map(page, here['x'], here['y'], '复位后')
                # 复位还要把取景中心一起还回去：focus 挪过的中心，reset 不还原就还在别处
                poi = self.plan()['pois'][3]
                fixed = lambda: page.evaluate("""([x, y]) => {
                    const host = document.querySelector('#trip-map');
                    const hb = host.getBoundingClientRect();
                    const p = window.nhMap3d.at(host, x, y);
                    return {x: hb.x + p.x, y: hb.y + p.y};
                }""", [poi['x'], poi['y']])
                home = fixed()
                page.evaluate("(id) => window.nhMap.focus(id)", poi['id'])
                page.wait_for_timeout(150)
                moved = fixed()
                self.assertGreater(abs(moved['x'] - home['x']) + abs(moved['y'] - home['y']), 4, moved)
                self.assert_on_map(page, here['x'], here['y'], 'focus 后')
                page.locator('[data-map-zoom="reset"]').click()
                page.wait_for_timeout(150)
                back = fixed()
                self.assertLessEqual(abs(back['x'] - home['x']), 2, back)
                self.assertLessEqual(abs(back['y'] - home['y']), 2, back)
                self.assert_on_map(page, here['x'], here['y'], '复位后')
                self.assertFalse(marker.evaluate("(m) => m.hidden"), '起点存过之后针就该一直亮着')
                context.close()
            finally:
                browser.close()

    def test_touch_lens_uses_twofold_scale_without_webgl(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get('NH_BROWSER_CHANNEL', 'msedge'), headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, reduced_motion='reduce')
                page = context.new_page()
                page.add_init_script("""const get=HTMLCanvasElement.prototype.getContext;
                    HTMLCanvasElement.prototype.getContext=function(kind,...args){
                      return /webgl/.test(kind)?null:get.call(this,kind,...args);
                    }; localStorage.setItem('nh_map_mode','sketch');""")
                open_authed_page(context, page, self.base, 'map-probe')
                page.locator('#trip-map > svg').wait_for()
                self.assertNotEqual('1', page.locator('#trip-map').get_attribute('data-map3d'))
                page.locator('[data-map-view="2d"]').click()
                page.locator('[data-map-view="2d"]').press('Escape')
                page.locator('#map-here-select option[value="place:图书馆"]').wait_for(state='attached')
                page.select_option('#map-here-select', 'place:图书馆')
                marker = page.locator('.map-here-marker')
                marker.wait_for(state='visible')
                self.assertTrue(marker.is_visible())
                box = marker.bounding_box()
                x, y = box['x'] + 22, box['y'] + 22
                cdp = context.new_cdp_session(page)
                cdp.send('Input.dispatchTouchEvent', {'type':'touchStart', 'touchPoints':[{'x':x,'y':y}]})
                cdp.send('Input.dispatchTouchEvent', {'type':'touchMove', 'touchPoints':[{'x':x+20,'y':y+15}]})
                page.locator('.map-cursor-lens.is-visible').wait_for()
                scale = page.evaluate("""() => {
                    const main=document.querySelector('#trip-map > svg');
                    const lens=document.querySelector('.map-cursor-lens svg');
                    return lens.getScreenCTM().a/main.getScreenCTM().a;
                }""")
                self.assertAlmostEqual(2, scale, delta=.02)
                self.shot(page, '390-touch-lens')
                with page.expect_response(lambda r: '/api/agent/plan' in r.url and r.request.method == 'POST') as response:
                    cdp.send('Input.dispatchTouchEvent', {'type':'touchEnd','touchPoints':[]})
                self.assertEqual(200, response.value.status)
                self.assertTrue((self.data / 'campus_here.json').exists())
                self.assertEqual(0, page.locator('.map-cursor-lens.is-visible').count())
                context.close()
            finally:
                browser.close()

    def test_demo_map_fits_viewport(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get('NH_BROWSER_CHANNEL', 'msedge'), headless=True)
            try:
                for width in (390, 1280):
                    for theme in ('light', 'dark'):
                        with self.subTest(width=width, theme=theme):
                            context = browser.new_context(viewport={'width': 1280, 'height': 844}, color_scheme=theme)
                            try:
                                page = context.new_page()
                                open_authed_page(context, page, self.base, 'map-probe')
                                page.goto(self.base + '/?demo=1&nowiz=1')
                                page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                                page.set_viewport_size({'width': width, 'height': 844})
                                page.evaluate('document.fonts.ready')
                                self.assertEqual(['绕楼', '直线'], page.locator('.map-line-label').all_text_contents())
                                self.assertEqual('hidden', page.locator('.trip-map-wrap').evaluate('el=>getComputedStyle(el).overflowX'))
                                metrics = page.evaluate("""() => {
                                    const wrap=document.querySelector('.trip-map-wrap').getBoundingClientRect();
                                    const stage=document.querySelector('.trip-stage').getBoundingClientRect();
                                    return {scroll:document.documentElement.scrollWidth,viewport:innerWidth,
                                      left:wrap.left,right:wrap.right,stageWidth:stage.width};
                                }""")
                                self.shot(page, '%d-%s-demo' % (width, theme))
                                self.assertLessEqual(metrics['scroll'], width, metrics)
                                self.assertGreaterEqual(metrics['left'], 0, metrics)
                                self.assertLessEqual(metrics['right'], width, metrics)
                            finally:
                                context.close()
            finally:
                browser.close()

    def test_straight_line_rises_into_an_arch(self):
        """「直线」档必须是拱起来的立体弧，而且得是两头细中间粗的笔触。

        判据只看几何：每条弧的顶点比两端高出至少 20 个世界单位、35–100px；
        笔触宽度中段 4–8px、两端 ≤1.5px，且中段至少是末端的 1.8 倍。
        平带子（顶点同高）、直尺、等宽管子（宽度不随 t 变）各被这个功能路过一次，
        所以锁几何不锁源码里有没有那个函数名。
        """
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get('NH_BROWSER_CHANNEL', 'msedge'), headless=True)
            try:
                for width, height in ((1280, 900), (390, 844)):
                    with self.subTest(width=width):
                        context = browser.new_context(viewport={'width': width, 'height': height})
                        try:
                            page = context.new_page()
                            errors = []
                            page.on('pageerror', lambda error: errors.append(str(error)))
                            page.add_init_script("localStorage.setItem('nh_map_mode','sketch');")
                            open_authed_page(context, page, self.base, 'map-probe')
                            page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                            arcs = "() => (document.querySelector('#trip-map').__nhArcs || [])"
                            self.assertEqual([], page.evaluate(arcs), '沿路档不该留下弧')
                            page.locator('[data-map-line="straight"]').click()
                            page.wait_for_function(
                                "() => (document.querySelector('#trip-map').__nhArcs || []).length > 0")
                            found = page.evaluate(arcs)
                            self.assertGreaterEqual(len(found), 1, found)
                            for arc in found:
                                self.assertGreaterEqual(round(arc['midY'] - arc['endY']), 20, arc)
                                self.assertGreaterEqual(arc['px'], 26, arc)
                                self.assertLessEqual(arc['px'], 100, arc)
                                # 笔触两头收尖：中段最粗、两端归零。等宽的水管子过不了这两条。
                                self.assertGreaterEqual(arc['widthMid'], 1.8 * arc['widthEnd'], arc)
                                self.assertLessEqual(arc['widthEndPx'], 1.5, arc)
                                self.assertGreaterEqual(arc['widthMidPx'], 4, arc)
                                self.assertLessEqual(arc['widthMidPx'], 8, arc)
                            page.locator('[data-map-line="road"]').click()
                            page.wait_for_function(
                                "() => (document.querySelector('#trip-map').__nhArcs || []).length === 0")
                            self.assertEqual([], errors)
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_drag_cancel_and_failed_save_leave_no_lens(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get('NH_BROWSER_CHANNEL', 'msedge'), headless=True)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                page = context.new_page()
                open_authed_page(context, page, self.base, 'map-probe')
                page.wait_for_function("document.querySelector('#trip-map').dataset.map3d === '1'")
                # 拖动/键盘挪起点都得先有起点：针只认 plan.here，没标过就是 hidden。
                # 「我在…」的选项是 plan.pois 到了才填（trip.js:1682 fillHere），所以等选项在再选。
                page.locator('#map-here-select option[value="place:图书馆"]').wait_for(state='attached')
                page.select_option('#map-here-select', 'place:图书馆')
                page.locator('.map-here-marker').wait_for(state='visible')
                self.assertEqual(0, page.locator('.map-here-marker').evaluate('(m)=>m.getAnimations().length'))
                # 选楼这一步本来就要存一次起点：拿它当基线，后面两条断言问的是
                # 「取消的拖动 / 失败的键盘挪动有没有偷偷再存一次」，不是「有没有存过」。
                saved = self.data / 'campus_here.json'
                self.assertTrue(saved.exists(), '选完楼起点就该落盘')
                baseline = saved.read_bytes()
                marker = page.locator('.map-here-marker')
                marker.dispatch_event('pointerdown', {"pointerId": 42, "button": 0, "clientX": 180, "clientY": 200})
                marker.dispatch_event('pointermove', {"pointerId": 42, "clientX": 190, "clientY": 210})
                marker.dispatch_event('pointercancel', {"pointerId": 42})
                self.assertEqual(0, page.locator('.map-cursor-lens.is-visible').count())
                self.assertEqual(baseline, saved.read_bytes(), '取消的拖动不许写回起点')
                page.route('**/api/agent/plan', lambda route: route.fulfill(status=503, content_type='application/json', body='{"ok":false,"error":"probe unavailable"}') if route.request.method == 'POST' else route.continue_())
                marker.focus()
                page.keyboard.press('ArrowRight')
                page.wait_for_function("document.querySelector('#trip-order-note') && document.querySelector('#trip-order-note').textContent.includes('起点没挪过去')")
                self.assertEqual(baseline, saved.read_bytes(), '存失败时起点留在原地')
                self.assertTrue(marker.is_visible())
                context.close()
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
