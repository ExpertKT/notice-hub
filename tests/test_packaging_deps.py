"""打包依赖的定点断言：requirements 与 spec 必须同时带上 LLM 那三个包。

为什么单独一个文件：这两处漏一个，源码树跑测试全绿、装出来的 exe 一跑就
ModuleNotFoundError（shift-demo 子命令已经这样红过一次）。断言锁的是
「声明」与「随包收」两件事都在，不是锁某个版本号写死。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = PROJECT_ROOT / "requirements.txt"
SPEC = PROJECT_ROOT / "packaging" / "noticehub.spec"

# 裁决层与摘要精炼真正 import 的三个顶层包名（发行名与导入名不同，分开列）。
LLM_DISTRIBUTIONS = ("langgraph", "langchain-core", "langchain-openai")
LLM_IMPORT_NAMES = ("langgraph", "langchain_core", "langchain_openai")


def _requirement_names(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9._-]+)", line)
        if match:
            names.add(match.group(1).lower().replace("_", "-"))
    return names


class PackagingDependencyTests(unittest.TestCase):
    def test_requirements_declare_every_llm_package(self) -> None:
        names = _requirement_names(REQUIREMENTS.read_text(encoding="utf-8"))
        missing = [n for n in LLM_DISTRIBUTIONS if n not in names]
        self.assertEqual([], missing, f"requirements.txt 缺 LLM 依赖: {missing}")

    def test_spec_collects_every_llm_package(self) -> None:
        """collect_all 循环里必须有这三个导入名：langgraph/langchain 有动态导入
        与随包数据（tiktoken 词表、langsmith schema），只写 hiddenimports 会漏。"""
        text = SPEC.read_text(encoding="utf-8")
        match = re.search(r"for package in \(([^)]*)\)", text)
        self.assertIsNotNone(match, "spec 里找不到 collect_all 的包名循环")
        listed = match.group(1)
        for name in LLM_IMPORT_NAMES:
            self.assertIn(f'"{name}"', listed, f"spec 未整包收 {name}")

    def test_function_level_import_stays_in_hiddenimports(self) -> None:
        """shift-demo 在函数里 import，静态分析看不见；这条是回归锁，别顺手删。"""
        text = SPEC.read_text(encoding="utf-8")
        self.assertIn('"tools.shift_demo_dates"', text)


if __name__ == "__main__":
    unittest.main()