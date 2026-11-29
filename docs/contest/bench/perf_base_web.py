"""前端首屏基线：1280/390 × 亮/暗，各测一次真实导航的 FCP、DCL、load 与长任务总时长。

用法：python perf_base_web.py <port> <token>
只读页面，不改任何数据。
"""
from __future__ import annotations

import json
import statistics
import sys

from playwright.sync_api import sync_playwright

VIEWPORTS = [(1280, 900), (390, 844)]
THEMES = ["light", "dark"]
ROUNDS = 3

COLLECT = """
() => new Promise((resolve) => {
  const nav = performance.getEntriesByType('navigation')[0] || {};
  const paint = performance.getEntriesByName('first-contentful-paint')[0] || {};
  const longTasks = performance.getEntriesByType('longtask') || [];
  resolve({
    fcp: paint.startTime || null,
    dcl: nav.domContentLoadedEventEnd || null,
    load: nav.loadEventEnd || null,
    longTaskMs: longTasks.reduce((sum, t) => sum + t.duration, 0),
    longTaskCount: longTasks.length,
  });
})
"""


def main(argv: list[str]) -> int:
    port, token = argv[1], argv[2]
    url = f"http://127.0.0.1:{port}/?token={token}"
    rows = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        for width, height in VIEWPORTS:
            for theme in THEMES:
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    color_scheme=theme,
                    has_touch=width == 390,
                )
                page = context.new_page()
                page.goto(url)  # 预热
                page.wait_for_timeout(1500)
                runs = []
                for _ in range(ROUNDS):
                    page.goto(url, wait_until="load")
                    page.wait_for_timeout(1200)
                    runs.append(page.evaluate(COLLECT))
                context.close()
                rows.append(
                    {
                        "viewport": f"{width}x{height}",
                        "theme": theme,
                        "fcp_ms": round(statistics.median([r["fcp"] or 0 for r in runs]), 1),
                        "dcl_ms": round(statistics.median([r["dcl"] or 0 for r in runs]), 1),
                        "load_ms": round(statistics.median([r["load"] or 0 for r in runs]), 1),
                        "long_task_ms": round(statistics.median([r["longTaskMs"] for r in runs]), 1),
                        "long_task_count": int(statistics.median([r["longTaskCount"] for r in runs])),
                    }
                )
        browser.close()
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
