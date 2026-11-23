"""文本归一化：同一句话的不同写法要能认成同一句。

记忆去重（store）和常做事项判重（agent_plan）都靠这里，两边各写一套迟早出现
「这边认成同一条、那边认成两条」。只做全角半角统一与去空白，不做模糊匹配。
"""

from __future__ import annotations

import unicodedata
from typing import Any


def key(text: Any) -> str:
    """比较用的键：NFKC 归一化 + 去掉所有空白。空串进、空串出。"""
    return "".join(unicodedata.normalize("NFKC", str(text or "")).split())
