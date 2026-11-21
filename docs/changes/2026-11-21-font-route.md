# [2026-11-21] 本机 WOFF2 路由

## 要求来源
界面的字体依赖：真实 TaskWebServer 提供 MiSans-ui.woff2 与 LXGWWenKai-ui.woff2；二进制响应、路径隔离、失败回 404，浏览器用 CDP 证明自定义字形确实在用。

## 改了什么
- `noticehub/webapp.py:3763`：新增 `_route_get_fonts(path)`，解码文件名，只读字体目录直接子文件与 `.woff2`，使用现有 `_reply` 返回二进制、`font/woff2`、`no-store`；越界、非字体、缺失、读取失败统一 404。
- `noticehub/routes.py:132`：在现有公开前缀路由表登记 `/fonts/*`，没有另加分派框架。
- `tests/test_font_routes.py:14`：新增 6 条真实服务用例，核对两份现有字体原始字节、响应头、缺失、8 种越界写法、非字体，以及 API 仍需鉴权。
- `tests/test_routes.py:75`：精确登记新增字体前缀，并同步路由数、处理函数数和公开前缀集合；原鉴权边界断言保留。
- `docs/wiki/changelog.md:8`：补充本次字体加载变化。
- `docs/changes/2026-11-21-font-route.md:1`：本批改动记录。

## 接线
`GET /fonts/<name>` → `routes.GET_PATTERN_ROUTES` → `_route_get_fonts` → `web_static/fonts/<name>` → `_reply`。字体不需要令牌；`GET /api/tasks` 不带令牌仍是 401。

## 验证
工作目录均为 `F:\nh-agent`，解释器 `F:\nh-agent\.venv\Scripts\python.exe`，TEMP/TMP 均为 `F:\qq-notice-hub\nh-tmp\rep-tmp`。启动前已核对 Python 命令行，没有其他测试或门禁并发。

命令：`.\.venv\Scripts\python.exe -X utf8 -m unittest -v tests.test_font_routes tests.test_routes`

第一轮原文：`Ran 20 tests in 12.799s` / `OK` / `RUN1_EXIT=0`。

第二轮原文：`Ran 20 tests in 15.384s` / `OK` / `RUN2_EXIT=0`。

命令：`.\.venv\Scripts\python.exe -X utf8 F:\qq-notice-hub\nh-tmp\rep-tmp\font_cdp_probe.py`

原文：`FONT_CDP_PROBE_PASS=2` / `CDP_EXIT=0`。Headless Edge 从真实 TaskWebServer 下载 MiSans 158020 字节与文楷 294224 字节，逐字节等于磁盘文件；CDP `CSS.getPlatformFontsForNode` 对两者分别返回 `isCustomFont:true,glyphCount:3`，字形样本为「群务台」。探针与浏览器 profile 均在 nh-tmp，已关闭测试服务和浏览器。

## 未做 / 存疑
无产品逻辑未验证项。此次只改字体读取路由与对应契约，按任务要求仅跑上述专项、未跑全量门禁；没有提交、推送、改版本或改动用户实例。界面的具体 CSS 字体分配与截图由界面自己的任务验收。本批未完成早先单独下发的 agent 工具、事件、记忆、默认 key 与语音方案任务。
