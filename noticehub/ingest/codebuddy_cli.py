"""CodeBuddy CLI 接入：候选路径探测、CLI 调用与输出 JSON 解析。

从 ``qq_digest`` 迁出的纯实现（供应链脱钩 K1）：本模块不 import qq_digest，
需要的 ``clean_child_env`` 在函数体内延迟取用，避免循环导入。
``qq_digest`` 保留同名转发与编排入口（``run_codebuddy`` / ``refine_with_dashscope``），
旧调用方与既有测试的 patch 面不变；新代码请直接使用本模块。
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Mapping, Sequence

from noticehub.application.pipeline_metrics import record_model_call

_CODEBUDDY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "timestamp": {"type": "string"},
                    "sender": {"type": "string"},
                    "text": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["timestamp", "sender", "text"],
            },
        },
        "notes": {"type": "string"},
    },
    "required": ["messages"],
}


def _codebuddy_candidates() -> list[str]:
    """CLI 候选路径：npm 包里的 bin 优先，其次是 headless 脚本。"""
    roots: list[str] = []
    for key in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(key, "")
        if base:
            roots.append(os.path.join(base, "npm"))
            roots.append(os.path.join(base, "Programs"))
    program_files = os.environ.get("ProgramFiles", "")
    if program_files:
        roots.append(program_files)
    # 环境变量缺失也要能找到：退回用户目录与常见安装根
    home = os.path.expanduser("~")
    roots.append(home)
    roots.append(os.path.join(home, "AppData", "Roaming", "npm"))
    roots.append(os.path.join(home, "AppData", "Local", "Programs"))
    roots.append("C:\\Program Files")
    roots.append("C:\\Program Files (x86)")
    found: list[str] = []
    for root in roots:
        found.append(os.path.join(root, "codebuddy-code", "bin", "codebuddy"))
        found.append(os.path.join(root, "codebuddy-code", "bin", "codebuddy.cmd"))
        found.append(os.path.join(root, "codebuddy", "cli", "dist", "codebuddy-headless.js"))
        found.append(os.path.join(root, "codebuddy-code", "cli", "dist", "codebuddy-headless.js"))
    return found


def detect_codebuddy_cli() -> str:
    """找一个能用的 CodeBuddy CLI；环境变量 ``QQ_DIGEST_CODEBUDDY_CLI`` 优先且不回落。"""
    override = os.environ.get("QQ_DIGEST_CODEBUDDY_CLI", "").strip()
    if override:
        return override if os.path.isfile(override) else ""
    for candidate in _codebuddy_candidates():
        if os.path.isfile(candidate):
            return candidate
    return ""


def extract_json_object(payload: str) -> Any:
    """从模型输出里掏出第一个 JSON 对象（容忍 ``` 围栏和前后废话）。"""
    text = (payload or "").strip()
    if not text:
        raise RuntimeError("模型返回空输出")
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError("模型输出 JSON 解析失败：没有找到 JSON 对象")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as error:
        raise RuntimeError(f"模型输出 JSON 解析失败：{error}") from error


def run_codebuddy(
    prompt: str,
    schema: Mapping[str, Any] | None = None,
    *,
    cli: str = "",
    timeout: int = 60,
    msg_ids: Sequence[str] = (),
) -> Any:
    """把 prompt 交给 CodeBuddy CLI，返回它输出的 JSON。"""
    target = cli or detect_codebuddy_cli()
    if not target:
        raise RuntimeError("没找到 CodeBuddy CLI，请检查安装路径或设置 QQ_DIGEST_CODEBUDDY_CLI")
    if not os.path.isfile(target):
        raise RuntimeError(f"CodeBuddy CLI 未找到：{target}")
    from noticehub.ingest.attachments import sanitize_llm_value
    body = json.dumps(
        {"prompt": sanitize_llm_value(prompt), "schema": sanitize_llm_value(schema or _CODEBUDDY_SCHEMA)},
        ensure_ascii=False,
    )
    if target.lower().endswith((".js", ".mjs", ".cjs")):
        command = ["node", target]
    else:
        command = [target]
    from noticehub.ingest.core import clean_child_env  # 延迟导入避免环

    try:
        env = clean_child_env()
        record_model_call(stage="codebuddy_cli", msg_ids=msg_ids)
        completed = subprocess.run(
            command,
            input=body,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"CodeBuddy CLI 超时（{timeout} 秒）") from error
    except OSError as error:
        raise RuntimeError(f"CodeBuddy CLI 无法启动：{error}") from error
    if completed.returncode != 0:
        raise RuntimeError(f"CodeBuddy CLI 退出码 {completed.returncode}，请检查 CLI 配置后重试")
    stdout = (completed.stdout or "").strip()
    if not stdout:
        raise RuntimeError("CodeBuddy CLI 返回空输出")
    return extract_json_object(stdout)