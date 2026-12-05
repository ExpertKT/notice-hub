"""Classify stored messages into notice, suspect, or noise and promote them."""
from __future__ import annotations
import datetime as dt
import json
import logging
import re
import secrets
from types import SimpleNamespace
from typing import Any
from noticehub.domain.events import event_level_blocks, merge_extracted_event
from noticehub.domain.time import iso
from noticehub.ingest.attachments import chat_completion
from noticehub.ingest.event_extract import CONFIDENCE_RANK, extract_events
from noticehub.platform.llm_json import parse_json
from noticehub.platform.timeutil import now_local
from noticehub.ingest.summarizer import analyse_records, classify_task_item, is_notice_item, is_quiet_group_item
from noticehub.qq.group_suggest import _local_model

LOGGER = logging.getLogger(__name__)

_HISTORY_PREVIEW_PAGE_SIZE = 20
_HISTORY_PREVIEW_SELECTION_LIMIT = 200

def _heuristic(row, settings):
    item = dict(row)
    item["message"] = SimpleNamespace(text=str(row.get("content", "")))
    if is_notice_item(item, settings): return "notice", "已有通知判定命中"
    if is_quiet_group_item(item, settings) or len(str(row.get("content", "")).strip()) < 5: return "noise", "安静群或短闲聊"
    return "suspect", "疑似通知，需人工确认"

# 让支持 json_schema 的后端按下面的形状输出，减少缺键与自造 verdict。
# 本地兜底照旧：不认这个参数的后端返回自由文本，走 _classify_batches 里的
# parse_json(expect="array")、按 msg_id 对齐、缺的按 8 条补齐，以及关键词猜测。
_VERDICT_LLM_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "inbox_verdicts",
        "strict": True,
        "schema": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "msg_id": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["notice", "suspect", "noise"]},
                    "reason": {"type": "string"},
                },
                "required": ["msg_id", "verdict", "reason"],
                "additionalProperties": False,
            },
        },
    },
}

def _call(client, settings, rows):
    prompt = "将消息分类为 notice/suspect/noise，返回 JSON 数组，每项含 msg_id,verdict,reason。\n" + json.dumps([{"msg_id":r["msg_id"],"content":r["content"]} for r in rows], ensure_ascii=False)
    if client: return client(prompt)
    backend = str(getattr(settings, "llm_backend", "auto") or "auto").strip().lower()
    if backend not in {"auto", "ollama", "openai", "codebuddy"}:
        raise RuntimeError(f"不支持的 LLM backend: {backend}")
    # 保险：auto 且 LLM 关着时绝不去起 codebuddy CLI（起不来会一直等到超时）。
    # 显式选 codebuddy 的用户意图明确，仍按原逻辑走；其它 backend 与以前一致。
    try_codebuddy = backend == "codebuddy" or (
        backend == "auto" and bool(getattr(settings, "llm_enabled", False))
    )
    if try_codebuddy:
        import qq_digest
        schema = getattr(qq_digest, "_CODEBUDDY_SCHEMA", '{"type":"array"}')
        try:
            data = qq_digest.run_codebuddy(
                prompt,
                schema,
                cli=str(getattr(settings, "codebuddy_cli", "") or ""),
                timeout=int(getattr(settings, "llm_timeout", 120) or 120),
            )
        except RuntimeError:
            if backend == "codebuddy":
                raise
        else:
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                data = data["items"]
            return json.dumps(data, ensure_ascii=False) if isinstance(data, (dict, list)) else str(data)
    model = _local_model(settings) if backend == "ollama" else settings.dashscope_model
    try:
        return chat_completion(
            settings,
            [{"role": "user", "content": prompt}],
            model=model,
            timeout=int(getattr(settings, "llm_timeout", 120) or 120),
            min_timeout=0,
            temperature=0,
            max_tokens=max(900, len(rows) * 140),
            thinking_fallback=True,
            response_format=_VERDICT_LLM_SCHEMA,
        )
    except Exception as exc:  # 调用方只看异常文本与状态，统一成 RuntimeError
        raise RuntimeError(str(exc)) from exc

def _note_verdict_error(store, error) -> None:
    """把「这一轮模型判不了」的原因写进 meta；模型这一轮没出过错就写空串清掉。

    手动线（``classify_messages``）与自动线（``classify_rows``）共用这一处，截断长度
    只有 400 一个口径：页面那行警告读的是同一个 meta，不能两条路两种说法。
    """
    if store is None: return
    store.meta_set("llm_verdict_error", str(error or "")[:400])


def classify_messages(settings, store, *, since=None, until=None, groups=None, limit=1000, client=None, progress=None, cancel=None):
    """notice=确定有事项/时间/要求；suspect=像通知但信息不全；noise=不是通知。

    ``llm_enabled`` 为假时整段跳过 LLM：不问 codebuddy、不发 HTTP，直接启发式。
    否则 ``llm_backend=auto`` 会先去起 codebuddy CLI，CLI 起不来就卡到 llm_timeout
    （默认 120s）× 每批 2 次重试，用户看到的是「正在启动」几百秒不动。
    显式传 ``client`` 属于调用方点名要用，照旧执行。

    手动这条路上模型判不了时会退回关键词猜测（``marks`` 非空），失败原因照样写进
    ``llm_verdict_error``——猜出来的判定不是模型给的，页面得说清这一点；成功跑完一轮
    也要把它清掉，否则设置页会一直挂一条已经不成立的警告。
    """
    rows=store.unmarked_messages(since=since, until=until, groups=groups, limit=limit)
    result=_classify_batches(settings, rows, store=store, client=client, progress=progress, cancel=cancel)
    result.pop("marks", None)
    # 手动线有 marks 也要记原因（不能照抄自动线那个「没答就不猜」的判据）；
    # 取消（cancelled）那一路也带着 llm_error，失败已经发生，一并记下。
    _note_verdict_error(store, result.get("llm_error"))
    return result

def classify_rows(settings, rows, *, store=None, client=None):
    """判定指定的这几行，返回 msg_id → {verdict, reason, method}。

    自动摘要线只判自己这一批，用它而不是 ``classify_messages``（后者会扫全库未判消息）。
    传了 ``store`` 就把结果落库，下一轮直接复用、收件箱也看得到。

    与手动那条路的区别：模型这一批没给出答案时，这里**不拿关键词猜测顶替真实判定**，
    而是把失败原因记进 ``llm_verdict_error`` 后抛 ``RuntimeError``。调用方
    （``schedule._verdicts``）会记下原因并退回规则判断；否则密钥一过期，真通知就被
    关键词判成「疑似」而整批静默归档，用户看不到任何解释。
    """
    if not rows: return {}
    result=_classify_batches(settings, list(rows), store=store, client=client, guess=False)
    error = str(result.get("llm_error") or "")
    if error and not result.get("marks"):
        _note_verdict_error(store, error)
        raise RuntimeError("模型判定不可用（%s）" % error)
    if store is not None and not error: _note_verdict_error(store, "")
    return {msg_id:{"verdict":verdict,"reason":reason,"method":method} for msg_id,verdict,reason,method in result.get("marks", [])}


def preview_history_messages(
    settings, store, *, since=None, until=None, groups=None, limit=1000, client=None, progress=None, cancel=None
):
    """Classify the chosen history without turning messages into tasks."""
    from qq_digest import normalize_for_match

    scope = {"since": since, "until": until, "groups": groups or (), "limit": limit}
    rows = store.history_preview_messages(**scope)
    classified = 0

    def report_progress(batch_size, total):
        nonlocal classified
        classified += batch_size
        progress(classified, total)

    result = _classify_batches(
        settings, [row for row in rows if not row.get("verdict")],
        client=client, progress=report_progress if progress else None, cancel=cancel,
    )
    store.save_history_preview_marks(result.pop("marks"))
    _note_verdict_error(store, result.get("llm_error"))
    if result.get("cancelled") or (cancel is not None and cancel()):
        return {**result, "cancelled": True}

    rows = store.history_preview_messages(**scope)
    counts = {"notice": 0, "suspect": 0, "noise": 0}
    for row in rows:
        verdict = row.get("verdict")
        if verdict in counts:
            counts[verdict] += 1
    candidates = [row for row in rows if row.get("verdict") in {"notice", "suspect"}]
    prepared = []
    clock = now_local()
    for row, item in zip(candidates, analyse_records(candidates)):
        if cancel is not None and cancel():
            return {**result, "cancelled": True}
        message = item["message"]
        text = message.text.strip()
        if not text:
            continue
        level = merge_extracted_event(
            item, extract_events(text, now=message.timestamp), confidence_rank=CONFIDENCE_RANK
        )
        deadline = item.get("deadline_dt")
        fingerprint = (normalize_for_match(text), iso(deadline))
        already_imported = bool(row.get("task_id"))
        uncertain_date = deadline is None or event_level_blocks(level, item)
        suspect = row["verdict"] == "suspect"
        task_classification = classify_task_item(item, settings)
        review_required = task_classification["status"] == "candidate"
        prepared.append((fingerprint, {
            "msg_id": row["msg_id"],
            "summary": (str(item.get("summary") or "").strip() or text.partition("\n")[0])[:200],
            "deadline": iso(deadline),
            "group": row.get("group_name") or row.get("group_id"),
            "category": item.get("category") or "info",
            "reason": str(row.get("reason") or "")[:220],
            "source_excerpt": text[:260],
            "sent_at": row["ts"],
            "expired": deadline is not None and deadline < clock,
            "uncertain": suspect or uncertain_date or review_required,
            "uncertain_date": uncertain_date,
            "suspect": suspect,
            "review_required": review_required,
            "confidence": task_classification["confidence"],
            "already_imported": already_imported,
        }))
    already_seen = {fingerprint for fingerprint, item in prepared if item["already_imported"]}
    items = []
    for fingerprint, item in prepared:
        item["suspected_duplicate"] = (
            not item["already_imported"] and bool(fingerprint[0]) and fingerprint in already_seen
        )
        item["duplicate"] = item["already_imported"] or item["suspected_duplicate"]
        already_seen.add(fingerprint)
        items.append(item)
    methods = {str(row["method"]) for row in rows if row.get("method")}
    method = next(iter(methods)) if len(methods) == 1 else ("mixed" if methods else result["method"])
    return {
        **result,
        "classified": sum(counts.values()),
        "counts": counts,
        "method": method,
        "preview_id": secrets.token_urlsafe(16),
        "preview_items": items,
    }


def summarize_history_preview(result):
    if not result or "preview_items" not in result:
        return result
    return {key: value for key, value in result.items() if key != "preview_items"}


def _active_history_preview(preview, preview_id):
    if not isinstance(preview_id, str) or not preview_id or len(preview_id) > 32:
        raise ValueError("预览编号无效，请重新提取通知")
    return bool(preview and preview.get("ok") and preview.get("preview_id") == preview_id)


def history_preview_page(store, preview, preview_id, filter_name="all", page=1, *, select=False):
    """Page over this extraction and check which messages still can be imported."""
    if not _active_history_preview(preview, preview_id):
        return {"ok": False, "error": "预览已失效，请重新提取通知"}
    risk_counts = dict.fromkeys(("all", "ready", "expired", "review", "duplicate", "imported", "unavailable"), 0)
    if filter_name not in risk_counts:
        raise ValueError("预览筛选条件无效")
    try:
        page_number = int(str(page))
    except ValueError:
        raise ValueError("预览页码必须是正整数") from None
    if page_number < 1:
        raise ValueError("预览页码必须是正整数")
    items = preview["preview_items"]
    current = store.history_preview_availability([item["msg_id"] for item in items])
    clock = iso(now_local())
    matches = []
    selectable = []
    selectable_total = 0
    for item in items:
        key = item["msg_id"]
        status, saved_deadline = current.get(key, ("", ""))
        available = key in current and not status
        deadline = saved_deadline if status else item["deadline"]
        expired = bool(deadline and deadline < clock)
        review = bool(item["uncertain"])
        suspected_duplicate = item.get("suspected_duplicate", item["duplicate"] and not item["already_imported"])
        groups = ["all"]
        if available:
            if expired:
                groups.append("expired")
            if review:
                groups.append("review")
            if suspected_duplicate:
                groups.append("duplicate")
            if len(groups) == 1:
                groups.append("ready")
        else:
            groups.append("imported" if status else "unavailable")
        for group in groups:
            risk_counts[group] += 1
        if filter_name not in groups:
            continue
        if not select:
            matches.append((item, status, available, deadline, expired, suspected_duplicate))
        if available and (filter_name != "all" or "ready" in groups):
            selectable_total += 1
            if select and len(selectable) < _HISTORY_PREVIEW_SELECTION_LIMIT:
                selectable.append(key)

    if select:
        return {
            "ok": True, "msg_ids": selectable, "selectable_total": selectable_total,
        }
    page_count = max(1, (len(matches) + _HISTORY_PREVIEW_PAGE_SIZE - 1) // _HISTORY_PREVIEW_PAGE_SIZE)
    page_number = min(page_number, page_count)
    offset = (page_number - 1) * _HISTORY_PREVIEW_PAGE_SIZE
    return {
        "ok": True, "counts": risk_counts, "page": page_number, "pages": page_count,
        "total": len(matches), "selectable_total": selectable_total,
        "items": [
            {
                **item, "deadline": deadline, "expired": expired, "imported_status": status,
                "duplicate": suspected_duplicate or bool(status),
                "already_imported": bool(status),
                "unavailable": not available and not status,
            }
            for item, status, available, deadline, expired, suspected_duplicate
            in matches[offset : offset + _HISTORY_PREVIEW_PAGE_SIZE]
        ],
    }


def _apply_history_preview_edit(item, edit):
    if not isinstance(edit, dict) or (edit.keys() - {"deadline", "pending"}):
        raise ValueError("只能修改预览通知的截止时间和导入状态")
    pending = edit.get("pending", False)
    if type(pending) is not bool:
        raise ValueError("导入状态无效")
    deadline = item["deadline"]
    if "deadline" in edit:
        value = edit["deadline"]
        if not isinstance(value, str) or (value and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", value)):
            raise ValueError("截止时间格式无效，请用日期时间框重新选择")
        try:
            deadline = iso(dt.datetime.fromisoformat(value)) if value else ""
        except ValueError:
            raise ValueError("截止时间无效，请重新选择日期和时间") from None
    return {**item, "deadline": deadline, "pending": pending, "original_deadline": item["deadline"]}


def import_history_preview(store, preview, preview_id, msg_ids, edits=None):
    """Validate the selected edits and use only the server's cached notification fields."""
    if not _active_history_preview(preview, preview_id):
        return {"ok": False, "error": "预览已失效，请重新提取通知"}
    if not isinstance(msg_ids, list) or not 1 <= len(msg_ids) <= _HISTORY_PREVIEW_SELECTION_LIMIT or any(
        not isinstance(key, str) or not key or len(key) > 256 for key in msg_ids
    ):
        raise ValueError("请勾选 1 到 200 条预览通知")
    if edits is not None and (not isinstance(edits, dict) or edits.keys() - set(msg_ids)):
        raise ValueError("只能修改本次勾选的预览通知")
    edits = edits or {}
    candidates = {item["msg_id"]: item for item in preview["preview_items"]}
    if any(key not in candidates for key in msg_ids):
        raise ValueError("所选通知不在这次预览中，请重新选择")
    imported, existing, unavailable = store.import_history_preview_items(
        [_apply_history_preview_edit(candidates[key], edits[key]) if key in edits else candidates[key]
         for key in dict.fromkeys(msg_ids)]
    )
    return {"ok": True, "imported": imported, "existing": existing, "unavailable": unavailable}

def _llm_key_rejected(exc: BaseException) -> bool:
    """密钥被拒（401/403）这一类只有换 key 才能解决，本轮再发请求没有意义。

    超时、连不上、5xx 都不算——那些下一批可能就好了，照旧重试。
    """
    status = getattr(exc, "status", None) or getattr(exc, "code", None)
    if status in (401, 403): return True
    text = str(exc).lower()
    return any(token in text for token in ("401", "403", "unauthorized", "invalid api key"))

def _classify_batches(settings, rows, *, store=None, client=None, progress=None, cancel=None, guess=True):
    counts={"notice":0,"suspect":0,"noise":0}; methods=[]; marks=[]; llm_error = ""
    use_llm = client is not None or bool(getattr(settings, "llm_enabled", False))

    def _method() -> str:
        if methods and all(x == "heuristic" for x in methods): return "heuristic"
        if methods and all(x == "llm" for x in methods): return "llm"
        return "mixed" if methods else "heuristic"

    def _cancelled() -> dict:
        # 已落库的保留；不报错，由调用方把状态标成 cancelled。
        return {"ok":True,"cancelled":True,"classified":sum(counts.values()),"counts":counts,"method":_method(),"error":"","llm_error":llm_error,"marks":marks}

    llm_down = False  # 本轮内密钥被拒后不再发请求；不跨调用、不写库、无配置项
    for start in range(0,len(rows),20):
        if cancel and cancel(): return _cancelled()
        batch=rows[start:start+20]; parsed=None
        if use_llm and not llm_down:
            for _ in range(2):
                if cancel and cancel(): return _cancelled()
                try: parsed=parse_json(_call(client,settings,batch), expect="array"); break
                except Exception as exc:
                    LOGGER.warning("LLM 判定第 %d 批失败，本批回退关键词判定：%s", start//20+1, exc)
                    if not llm_error: llm_error = str(exc) or exc.__class__.__name__
                    if _llm_key_rejected(exc): llm_down = True; break
        if parsed is None:
            if not guess and use_llm:
                # 自动摘要线：模型没答就是没答。关键词猜测只留在手动那条路上——
                # 用它顶替真实判定会把密钥过期的通知误判成「疑似」而整批丢掉。
                continue
            methods.append("heuristic"); results=[(r["msg_id"], *_heuristic(r,settings)) for r in batch]
        else:
            ids = {str(r["msg_id"]) for r in batch}
            by_id = {str(x.get("msg_id")): x for x in parsed if str(x.get("msg_id", "")) in ids}
            missing = [r for r in batch if str(r["msg_id"]) not in by_id]
            for offset in range(0, len(missing), 8):
                retry_batch = missing[offset:offset + 8]
                if not retry_batch: break
                if cancel and cancel(): break  # 停掉本批补齐；本批已拿到的结果照常落库
                if llm_down: break  # 密钥已被拒，补齐也不再发请求
                try:
                    retry = parse_json(_call(client, settings, retry_batch), expect="array")
                    retry_ids = {str(r["msg_id"]) for r in retry_batch}
                    by_id.update({str(x.get("msg_id")): x for x in retry if str(x.get("msg_id", "")) in retry_ids})
                except Exception as exc:
                    LOGGER.warning("LLM 判定第 %d 批补齐失败，回退关键词判定：%s", start//20+1, exc)
                    if not llm_error: llm_error = str(exc) or exc.__class__.__name__
                    if _llm_key_rejected(exc): llm_down = True
            methods.append("llm" if len(by_id) == len(batch) else "mixed")
            results = []
            for row in batch:
                item = by_id.get(str(row["msg_id"]))
                verdict, reason = ((str(item.get("verdict", "suspect")), str(item.get("reason", ""))) if item else _heuristic(row, settings))
                results.append((str(row["msg_id"]), verdict, reason))
        for msg_id, verdict, reason in results:
            if verdict not in counts: verdict="suspect"
            if store is not None: store.save_mark(msg_id,verdict,reason,methods[-1])
            marks.append((msg_id,verdict,reason,methods[-1])); counts[verdict]+=1
        if progress: progress(len(batch),len(rows))
    return {"ok":True,"classified":sum(counts.values()),"counts":counts,"method":_method(),"error":"","llm_error":llm_error,"marks":marks}

def promote(settings, store, msg_id, *, title=None, due=None):
    # 收件箱默认把纯占位符噪声藏起来，但「把这条转成待办」是用户明确点的，
    # 所以这里要连噪声一起找，否则会莫名其妙报「消息不存在或未分类」。
    items=store.inbox_items(limit=100000,q=None,include_noise=True); row=next((x for x in items if x["msg_id"]==str(msg_id)),None)
    if not row: return {"ok":False,"task_id":None,"error":"消息不存在或未分类"}
    existing=store.inbox_items(limit=1000,include_noise=True); old=next((x for x in existing if x["msg_id"]==str(msg_id) and x.get("task_id")),None)
    if old: return {"ok":True,"task_id":old["task_id"],"error":""}
    # ponytail: 与 service._sync_tasks 保持同一 task_key（裸 msg_id），否则同一条消息
    # 先被自动建任务、再 promote 会生成第二条任务。
    task_id=store.upsert_task(task_key=str(msg_id),summary=title or row["content"],deadline=due or "",groups=[row["group_name"]],sender=row["sender_name"],evidence=row["content"],source="inbox")
    store.save_mark(msg_id,row["verdict"],row["reason"],row["method"],task_id)
    return {"ok":bool(task_id),"task_id":task_id,"error":"" if task_id else "任务创建失败"}
