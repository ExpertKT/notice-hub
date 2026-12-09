#!/usr/bin/env python3
"""群消息本地分析内核。

这个模块只做「不碰网络、不碰数据库」的纯计算：
文本清洗、时间解析、各种导出文件的解包、截止时间抽取、打分分类、
去重与文案，以及可选的模型精炼（调用方传 api_key 才会联网）。

命令行入口在 ``main.py``，这里保留 ``build_parser``/``main`` 只是为了兼容旧调用。
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import html
import html.parser
import io
import json
import logging
import math
import mimetypes
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

# 供应链脱钩 K1：CodeBuddy CLI 与模型精炼的纯实现迁到 noticehub.ingest 下，
# 这里保留同名转发（编排入口 run_codebuddy / refine_with_dashscope 仍在本模块），
# 旧调用方与既有测试的 patch 面不变。
from noticehub.ingest.codebuddy_cli import (
    _CODEBUDDY_SCHEMA,
    _codebuddy_candidates,
    detect_codebuddy_cli,
    extract_json_object,
)
from noticehub.ingest.llm_refine import (
    _DEFAULT_ENDPOINT,
    _LLM_ITEM_LIMIT,
    _LLM_TEXT_LIMIT,
    _OLLAMA_ENDPOINT,
    _REFINE_CLI_SCHEMA,
    _REFINE_LLM_SCHEMA,
    _has_value,
    _item_source,
    _merge_refined,
    _post_chat,
    _refine_item_id,
    _refine_via_http,
    build_llm_prompt,
)

# 供应链脱钩：内核纯计算部分（词表、时间解析、打分、去重、文案）已迁到
# noticehub.ingest.core，这里保留同名转发。旧调用方（parse_* / sort_items /
# render_markdown / main）与本模块的 patch 面不变。
from noticehub.ingest.core import (  # noqa: F401
    ACADEMIC_WORDS,
    ACK_ONLY,
    ACTION_WORDS,
    ADMIN_WORDS,
    ATTACHMENT_PLACEHOLDER,
    AUTHORITY_WORDS,
    CATEGORIES,
    CHATTER_MARKERS,
    DIRECTIVE_WORDS,
    Message,
    URGENT_WORDS,
    _CLOCK_CN_RE,
    _CLOCK_COLON_RE,
    _CN_NUMERALS,
    _DATE_TIME_PATTERNS,
    _HOUR_TOKEN,
    _INVISIBLE,
    _ISO_DATE_RE,
    _LINK_RE,
    _QUESTION_MARKS,
    _QUESTION_TAIL,
    _RANGE_RE,
    _SENTENCE_SPLIT,
    _SPACE_RUN,
    _WEEKDAY_INDEX,
    _WEEKDAY_RE,
    _YMD_RE,
    _build_date,
    _build_datetime,
    _clock_in,
    _day_shift,
    _from_epoch,
    _hits,
    _item_group,
    _item_text,
    _norm_groups,
    _similarity,
    _to_int,
    _trim,
    _weekday_date,
    analyze_message,
    clean_child_env,
    clean_text,
    dedupe_items,
    extract_deadline,
    extract_links,
    format_deadline,
    has_directive_notice,
    is_colloquial_question,
    item_group,
    local_action,
    local_summary,
    normalize_for_match,
    parse_timestamp,
    short_summary,
    similar_text,
)







# 纯应对话术：只有这些内容的群聊消息不算通知

# 附件占位符：QQ/微信把文件、图片折叠成这种前缀


# 结构化解包时，哪些键名大概率装正文 / 发送者 / 时间 / 群名
TEXT_KEYS = ("text", "content", "message", "msg", "body", "plaintext", "plain_text", "strContent", "str_content")
SENDER_KEYS = ("sender", "senderName", "sender_name", "from", "nickname", "nickName", "displayName", "talkerName", "name")
TIME_KEYS = ("timestamp", "time", "createTime", "create_time", "sendTime", "send_time", "date", "datetime", "ts")
GROUP_NAME_KEYS = ("groupName", "group_name", "chatName", "chat_name", "peerName", "peer_name", "roomName", "title")

SUPPORTED_EXTS = (
    ".json",
    ".jsonl",
    ".txt",
    ".html",
    ".htm",
    ".mhtml",
    ".mht",
    ".eml",
    ".zip",
)

# --------------------------------------------------------------------------
# 消息对象
# --------------------------------------------------------------------------




# --------------------------------------------------------------------------
# 文本基础处理
# --------------------------------------------------------------------------







def decode_bytes(raw: bytes, encoding: str = "") -> str:
    """尽量把字节解成文本：显式编码优先，其次 BOM，最后 UTF-8/GB18030 兜底。"""
    if not isinstance(raw, (bytes, bytearray)):
        return raw if isinstance(raw, str) else ""
    blob = bytes(raw)
    if encoding:
        try:
            return blob.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            pass
    for bom, name in (
        (b"\xef\xbb\xbf", "utf-8-sig"),
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xff\xfe", "utf-16"),
        (b"\xfe\xff", "utf-16"),
    ):
        if blob.startswith(bom):
            try:
                return blob.decode(name)
            except UnicodeDecodeError:
                break
    for name in ("utf-8", "gb18030", "big5"):
        try:
            return blob.decode(name)
        except UnicodeDecodeError:
            continue
    return blob.decode("utf-8", "replace")


# --------------------------------------------------------------------------
# 时间解析
# --------------------------------------------------------------------------













# --------------------------------------------------------------------------
# 导出的 HTML / JSON / MHTML 解包
# --------------------------------------------------------------------------


class HTMLTextExtractor(html.parser.HTMLParser):
    """把 HTML 压成纯文本：丢掉脚本样式，块级标签换行，保留文字与换行结构。"""

    _SKIP = {"script", "style", "noscript", "template", "svg"}
    _BLOCK = {
        "p", "div", "br", "li", "tr", "td", "th", "section", "article",
        "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "table",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in self._SKIP:
            self._skip_depth += 1
            return
        if name in self._BLOCK:
            self._chunks.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self._BLOCK:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if name in self._BLOCK:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if data:
            self._chunks.append(data)

    def text(self) -> str:
        joined = "".join(self._chunks)
        lines = [html.unescape(line).strip() for line in joined.splitlines()]
        return "\n".join(line for line in lines if line)


def html_to_text(markup: str) -> str:
    """HTML → 纯文本（保留分段）。解析失败时退回粗暴去标签。"""
    if not markup:
        return ""
    parser = HTMLTextExtractor()
    try:
        parser.feed(str(markup))
        parser.close()
        return parser.text()
    except Exception:  # noqa: BLE001 - 解析器对脏 HTML 不该让整批导出失败
        return clean_text(re.sub(r"<[^>]+>", " ", str(markup)))


def looks_like_message(node: Mapping[str, Any]) -> bool:
    """结构上像不像一条消息：有正文，且至少有发送者或时间之一。"""
    if not isinstance(node, Mapping):
        return False
    has_text = any(isinstance(node.get(key), str) and node.get(key).strip() for key in TEXT_KEYS)
    if not has_text:
        return False
    has_sender = any(node.get(key) for key in SENDER_KEYS)
    has_time = any(node.get(key) for key in TIME_KEYS)
    return bool(has_sender or has_time)


def walk_json(node: Any) -> Iterator[Mapping[str, Any]]:
    """深度优先遍历任意 JSON 结构，产出所有 dict 节点。"""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            yield current
            for value in current.values():
                if isinstance(value, (Mapping, list)):
                    stack.append(value)
        elif isinstance(current, list):
            for value in current:
                if isinstance(value, (Mapping, list)):
                    stack.append(value)


def extract_text_from_object(node: Mapping[str, Any]) -> str:
    """从消息对象里取正文：优先已知正文键，其次看嵌套的内容对象。"""
    for key in TEXT_KEYS:
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value)
    for key in ("content", "elements", "payload"):
        value = node.get(key)
        if isinstance(value, Mapping):
            nested = extract_text_from_object(value)
            if nested:
                return nested
        elif isinstance(value, list):
            pieces = []
            for item in value:
                if isinstance(item, Mapping):
                    piece = extract_text_from_object(item)
                    if piece:
                        pieces.append(piece)
                elif isinstance(item, str):
                    pieces.append(clean_text(item))
            if pieces:
                return clean_text(" ".join(pieces))
    return ""


def find_sender(node: Mapping[str, Any]) -> str:
    for key in SENDER_KEYS:
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value)
        if isinstance(value, Mapping):
            for inner in ("name", "nickname", "displayName", "uid", "uin"):
                candidate = value.get(inner)
                if isinstance(candidate, str) and candidate.strip():
                    return clean_text(candidate)
    return ""


def find_timestamp(node: Mapping[str, Any]) -> dt.datetime | None:
    for key in TIME_KEYS:
        if key in node:
            stamp = parse_timestamp(node.get(key))
            if stamp is not None:
                return stamp
    return None


def find_group_name(node: Mapping[str, Any]) -> str:
    for key in GROUP_NAME_KEYS:
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value)
    return ""


def parse_text_messages(raw: str, source: str = "") -> list[Message]:
    """解析「时间 发送者: 正文」这类纯文本聊天导出。"""
    messages: list[Message] = []
    pending: list[str] = []
    head = re.compile(
        r"^\s*(?P<time>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\s+"
        r"(?P<sender>[^:：]{1,32})[:：]\s*(?P<text>.*)$"
    )
    for line in str(raw).splitlines():
        found = head.match(line)
        if found:
            if pending:
                messages.append(Message(None, "", clean_text(" ".join(pending)), source))
                pending = []
            messages.append(
                Message(
                    parse_timestamp(found.group("time")),
                    found.group("sender").strip(),
                    clean_text(found.group("text")),
                    source,
                )
            )
            continue
        if line.strip():
            pending.append(line.strip())
    if pending:
        messages.append(Message(None, "", clean_text(" ".join(pending)), source))
    return [m for m in messages if m.text]


def parse_mhtml_messages(raw: bytes, source: str = "") -> list[Message]:
    """解析 MHTML/EML：取出 text/html 或 text/plain 部分再按文本消息解析。"""
    messages: list[Message] = []
    try:
        parsed = BytesParser(policy=email_policy.default).parsebytes(raw)
    except Exception:  # noqa: BLE001
        return messages
    for part in parsed.walk():
        ctype = (part.get_content_type() or "").lower()
        if ctype not in {"text/html", "text/plain"}:
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:  # noqa: BLE001
            continue
        body = decode_bytes(payload, part.get_content_charset() or "")
        if ctype == "text/html":
            body = html_to_text(body)
        messages.extend(parse_text_messages(body, source))
    return messages


def _messages_from_json(payload: Any, source: str) -> list[Message]:
    found: list[Message] = []
    for node in walk_json(payload):
        if not looks_like_message(node):
            continue
        text = extract_text_from_object(node)
        if not text:
            continue
        found.append(
            Message(
                find_timestamp(node),
                find_sender(node),
                text,
                find_group_name(node) or source,
            )
        )
    return found


def load_messages_from_bytes(raw: bytes, name: str = "", source: str = "") -> list[Message]:
    """按扩展名猜格式并解析；认不出就按纯文本处理。"""
    label = (name or source or "").lower()
    if label.endswith((".mhtml", ".mht", ".eml")):
        return parse_mhtml_messages(raw, source)
    text = decode_bytes(raw)
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            return _messages_from_json(json.loads(stripped), source)
        except json.JSONDecodeError:
            pass
    if "<html" in stripped[:2048].lower() or "<body" in stripped[:2048].lower():
        return parse_text_messages(html_to_text(stripped), source)
    return parse_text_messages(text, source)


def load_messages_from_file(path: str | os.PathLike[str], source: str = "") -> list[Message]:
    target = Path(path)
    if not target.is_file():
        return []
    return load_messages_from_bytes(target.read_bytes(), target.name, source or target.stem)


def collect_input_files(path: str | os.PathLike[str]) -> list[Path]:
    """收集输入：单文件直接收；目录递归收；zip 里的成员解到临时目录不收，交由调用方解。"""
    root = Path(path)
    if root.is_file():
        return [root] if root.suffix.lower() in SUPPORTED_EXTS or root.suffix else [root]
    if not root.is_dir():
        return []
    found: list[Path] = []
    for candidate in sorted(root.rglob("*")):
        if not candidate.is_file():
            continue
        if candidate.name.startswith("."):
            continue
        found.append(candidate)
    return found


# --------------------------------------------------------------------------
# 过滤、去重、相似度
# --------------------------------------------------------------------------


def dedupe_messages(messages: Iterable[Message]) -> list[Message]:
    """同一条消息被多处导出时只留一份：正文 + 发送者 + 分钟级时间相同即视为重复。"""
    seen: set[tuple[str, str, str]] = set()
    kept: list[Message] = []
    for message in messages:
        stamp = message.timestamp.strftime("%Y%m%d%H%M") if message.timestamp else ""
        key = (normalize_for_match(message.text), message.sender.strip(), stamp)
        if key in seen:
            continue
        seen.add(key)
        kept.append(message)
    return kept


def filter_by_time(
    messages: Iterable[Message],
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
) -> list[Message]:
    kept = []
    for message in messages:
        stamp = message.timestamp
        if stamp is None:
            kept.append(message)
            continue
        if since is not None and stamp < since:
            continue
        if until is not None and stamp > until:
            continue
        kept.append(message)
    return kept


def filter_by_groups(messages: Iterable[Message], groups: Iterable[str]) -> list[Message]:
    wanted = {str(g).strip() for g in groups if str(g).strip()}
    if not wanted:
        return list(messages)
    return [m for m in messages if str(m.source or "").strip() in wanted]




















# --------------------------------------------------------------------------
# 语气判断
# --------------------------------------------------------------------------







# --------------------------------------------------------------------------
# 截止时间抽取
# --------------------------------------------------------------------------






















# --------------------------------------------------------------------------
# 打分与分类
# --------------------------------------------------------------------------







# --------------------------------------------------------------------------
# 本地文案
# --------------------------------------------------------------------------











def sort_items(items: Sequence[Mapping[str, Any]], now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """排序：有截止时间的靠前（近的优先），其次分数高的。"""
    anchor = now or dt.datetime.now()

    def key(item: Mapping[str, Any]) -> tuple:
        deadline = item.get("deadline") or item.get("deadline_dt")
        if isinstance(deadline, dt.datetime):
            distance = abs((deadline - anchor).total_seconds())
        else:
            distance = float("inf")
        try:
            score = -int(item.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        return (distance, score, str(item.get("msg_id") or ""))

    return [dict(item) for item in sorted(items, key=key)]


# --------------------------------------------------------------------------
# 模型精炼（可选；只有调用方给了 api_key / CLI 才会联网）
# 纯实现已迁至 noticehub.ingest.codebuddy_cli / noticehub.ingest.llm_refine，
# 本模块保留编排入口与同名转发，旧调用与测试 patch 面不变。
# --------------------------------------------------------------------------

LOGGER = logging.getLogger(__name__)


def run_codebuddy(
    prompt: str,
    schema: Mapping[str, Any] | None = None,
    *,
    cli: str = "",
    timeout: int = 60,
) -> Any:
    """把 prompt 交给 CodeBuddy CLI，返回它输出的 JSON（兼容入口）。

    探测与解析用本模块命名空间里的转发名，既有测试对
    ``qq_digest.detect_codebuddy_cli`` / ``qq_digest.subprocess.run`` 的 patch 仍然生效。
    """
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
    try:
        completed = subprocess.run(
            command,
            input=body,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=clean_child_env(),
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


def refine_with_dashscope(
    items: Sequence[Mapping[str, Any]],
    api_key: str,
    model: str = "qwen-plus",
    endpoint: str = "",
    timeout: int = 60,
    *,
    retries: int = 2,
    backoff: float = 1.5,
    raw_response: Any = None,
    backend: str = "",
    reference: dt.datetime | None = None,
    notes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """用模型改写摘要/动作/类别/截止时间。失败一律抛 RuntimeError，由调用方决定是否回退。

    ``reference`` 是判断模型给的时间说不说得通的参考时刻（默认取当前时间），
    ``notes`` 是可选的列表，被闸门拦下的原因会追加进去，供调用方写进页面的失败提示。

    编排留在本模块：CLI 探测/调用经本模块命名空间的转发名（既有测试 patch
    ``qq_digest.detect_codebuddy_cli`` / ``qq_digest.run_codebuddy`` 仍拦得住），
    HTTP 路与合并走 llm_refine 的纯实现。
    """
    selected = (backend or os.environ.get("QQ_DIGEST_LLM_BACKEND", "") or "auto").strip().lower()
    batch = list(items)[:_LLM_ITEM_LIMIT]
    if not batch:
        return []

    def via_http() -> list[dict[str, Any]]:
        return _refine_via_http(
            batch, api_key, model, endpoint, timeout,
            retries=retries, backoff=backoff, backend=selected,
            reference=reference, notes=notes,
        )

    if selected in ("codebuddy", "cli"):
        cli = detect_codebuddy_cli()
        content = run_codebuddy(build_llm_prompt(batch), _REFINE_CLI_SCHEMA, cli=cli, timeout=timeout)
        return _merge_refined(batch, content, reference=reference, notes=notes)
    if selected == "ollama":
        return via_http()
    if selected in ("http", "dashscope"):
        return via_http()
    if selected in ("auto", ""):
        cli = detect_codebuddy_cli()
        if cli:
            try:
                content = run_codebuddy(build_llm_prompt(batch), _REFINE_CLI_SCHEMA, cli=cli, timeout=timeout)
                return _merge_refined(batch, content, reference=reference, notes=notes)
            except RuntimeError:
                return via_http()
        if not api_key:
            raise RuntimeError("未配置 DASHSCOPE_API_KEY，也没有可用的 CodeBuddy CLI")
        return via_http()
    # openai / 其它兼容 OpenAI 协议的写法一律走 HTTP
    return via_http()


# --------------------------------------------------------------------------
# 兼容用的命令行入口（真正的 CLI 在 main.py）
# --------------------------------------------------------------------------


def parse_cli_datetime(value: str | None) -> dt.datetime | None:
    return parse_timestamp(value) if value else None


def default_output_path() -> Path:
    return Path.cwd() / "digest.md"


def render_markdown(messages: Sequence[Message], *, title: str = "群消息摘要") -> str:
    lines = [f"# {title}", ""]
    for message in messages:
        stamp = format_deadline(message.timestamp) or "时间未知"
        lines.append(f"- **{stamp} · {message.sender or '未知'}**：{local_summary(message.text, 120)}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="群消息本地分析（兼容入口）")
    parser.add_argument("path", nargs="?", help="导出文件或目录")
    parser.add_argument("--output", "-o", default="", help="输出 Markdown 的路径")
    parser.add_argument("--since", default="", help="起始时间")
    parser.add_argument("--until", default="", help="结束时间")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if not args.path:
        build_parser().print_help()
        return 2
    messages: list[Message] = []
    for path in collect_input_files(args.path):
        messages.extend(load_messages_from_file(path))
    messages = dedupe_messages(messages)
    messages = filter_by_time(messages, parse_cli_datetime(args.since), parse_cli_datetime(args.until))
    target = Path(args.output) if args.output else default_output_path()
    target.write_text(render_markdown(messages), encoding="utf-8")
    print(f"已写出 {target}（{len(messages)} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


