"""Classify stored messages into notice, suspect, or noise and promote them."""
from __future__ import annotations
import json
import logging
from types import SimpleNamespace
from typing import Any
from noticehub.ingest.attachments import chat_completion
from noticehub.application.decision_trace import record_step
from noticehub.platform.llm_json import parse_json
from noticehub.ingest.summarizer import is_notice_item, is_quiet_group_item
from noticehub.qq.group_suggest import _local_model

LOGGER = logging.getLogger(__name__)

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
    msg_ids = [str(row["msg_id"] or "") for row in rows]
    backend = str(getattr(settings, "llm_backend", "auto") or "auto").strip().lower()
    if backend not in {"auto", "ollama", "openai", "codebuddy"}:
        raise RuntimeError(f"不支持的 LLM backend: {backend}")
    # 保险：auto 且 LLM 关着时绝不去起 codebuddy CLI（起不来会一直等到超时）。
    # 显式选 codebuddy 的用户意图明确，仍按原逻辑走；其它 backend 与以前一致。
    try_codebuddy = backend == "codebuddy" or (
        backend == "auto" and bool(getattr(settings, "llm_enabled", False))
    )
    if try_codebuddy:
        from noticehub.ingest import codebuddy_cli
        schema = getattr(codebuddy_cli, "_CODEBUDDY_SCHEMA", '{"type":"array"}')
        try:
            data = codebuddy_cli.run_codebuddy(
                prompt,
                schema,
                cli=str(getattr(settings, "codebuddy_cli", "") or ""),
                timeout=int(getattr(settings, "llm_timeout", 120) or 120),
                msg_ids=msg_ids,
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
            msg_ids=msg_ids,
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
                try:
                    parsed = parse_json(_call(client, settings, batch), expect="array")
                    break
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
            if store is not None:
                store.save_mark(msg_id,verdict,reason,methods[-1])
                record_step(store, msg_id, "candidate", {"notice": "pass", "suspect": "pending", "noise": "reject"}[verdict], {"notice": "已有通知判定命中", "suspect": "疑似通知，需人工确认", "noise": "安静群或短闲聊"}[verdict])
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
    if task_id: record_step(store, msg_id, "promote", "pass", "")
    return {"ok":bool(task_id),"task_id":task_id,"error":"" if task_id else "任务创建失败"}
