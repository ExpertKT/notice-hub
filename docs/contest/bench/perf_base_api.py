"""接口耗时基线：对同一实例同一端点连打 N 次，报中位数与 p90（毫秒）。

用法：python perf_base_api.py <port> <token>
只读，不改任何数据。
"""
from __future__ import annotations

import json
import statistics
import sys
import time
import urllib.request

ENDPOINTS = [
    ("/api/health", "健康检查"),
    ("/api/overview", "首页聚合负载"),
    ("/api/agent/plan", "行程规划"),
    ("/api/tasks", "待办列表"),
    ("/api/notices", "通知流"),
    ("/api/inbox", "收件箱"),
    ("/", "整页 HTML"),
]

ROUNDS = 9


def fetch(url: str) -> tuple[float, int]:
    start = time.perf_counter()
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
        body = resp.read()
        code = resp.status
    return (time.perf_counter() - start) * 1000.0, len(body)


def main(argv: list[str]) -> int:
    port, token = argv[1], argv[2]
    base = f"http://127.0.0.1:{port}"
    rows = []
    for path, label in ENDPOINTS:
        sep = "&" if "?" in path else "?"
        url = f"{base}{path}{sep}token={token}"
        first, size = fetch(url)  # 预热，不计入
        samples = []
        for _ in range(ROUNDS):
            ms, _size = fetch(url)
            samples.append(ms)
        rows.append(
            {
                "path": path,
                "label": label,
                "warmup_ms": round(first, 1),
                "median_ms": round(statistics.median(samples), 1),
                "p90_ms": round(sorted(samples)[int(len(samples) * 0.9) - 1], 1),
                "max_ms": round(max(samples), 1),
                "kb": round(size / 1024, 1),
            }
        )
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
