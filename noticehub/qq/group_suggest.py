"""Suggest QQ groups to subscribe to using the configured LLM with safe heuristics fallback."""
from __future__ import annotations

import copy
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from noticehub.ingest.attachments import chat_completion


_CACHE_TTL = 600.0
_cache_lock = threading.Lock()
_model_probe: dict[str, tuple[float, str]] = {}
_result_cache: dict[tuple[tuple[str, ...], str, str], tuple[float, dict[str, Any]]] = {}


def _clear_caches() -> None:
    """Reset process-local caches; intended for tests and controlled reloads."""
    with _cache_lock:
        _model_probe.clear()
        _result_cache.clear()


def _local_model(settings: Any) -> str:
    endpoint = str(getattr(settings, "dashscope_endpoint", "") or "")
    fallback = str(getattr(settings, "dashscope_model", "") or "")
    now = time.monotonic()
    with _cache_lock:
        cached = _model_probe.get(endpoint)
        if cached and now - cached[0] < _CACHE_TTL:
            return cached[1]
        if cached:
            _model_probe.pop(endpoint, None)
    try:
        tags_url = endpoint.split("/v1/", 1)[0].rstrip("/") + "/api/tags"
        request = urllib.request.Request(tags_url, method="GET")
        with urllib.request.urlopen(request, timeout=min(int(getattr(settings, "llm_timeout", 60) or 60), 10)) as response:
            models = json.loads(response.read().decode()).get("models", [])
        names = [str(item.get("name") or item.get("model") or "") for item in models if isinstance(item, dict)]
        small = next((name for name in names if "qwen3.5" in name.lower() and "9b" in name.lower()), "")
        selected = small or fallback
    except Exception:
        return fallback
    with _cache_lock:
        _model_probe[endpoint] = (now, selected)
    return selected

from noticehub.platform.llm_json import parse_json

KEYWORDS = {
    "course": ("课程", "教务", "学院", "班级", "专业", "考试", "上课", "作业", "通知", "年级"),
    "activity": ("社团", "活动", "协会", "讲座", "比赛", "招新", "志愿"),
    "market": ("二手", "交易", "闲置", "买卖", "出物"),
    "chat": ("闲聊", "聊天", "水群", "摸鱼", "交流群"),
}
CATEGORIES = ("course", "activity", "market", "chat", "other")

# 与 _llm 里实际解析的形状一致：外层 {"groups": [...]}，每项 group_id / category / reason。
# 后端不认 response_format 时仍会返回自由文本，下面 parse_json、逐条校验与
# 「必须覆盖全部群」的检查都是兜底，别删。
_GROUP_LLM_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "group_categories",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "groups": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "group_id": {"type": "string"},
                            "category": {"type": "string", "enum": list(CATEGORIES)},
                            "reason": {"type": "string"},
                        },
                        "required": ["group_id", "category", "reason"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["groups"],
            "additionalProperties": False,
        },
    },
}


def _heuristic(groups: list[dict[str, Any]], error: str = "") -> dict[str, Any]:
    output = []
    for group in groups:
        gid = str(group.get("group_id") or group.get("id") or "")
        name = str(group.get("group_name") or group.get("name") or gid)
        category = "other"
        for candidate in CATEGORIES[:-1]:
            if any(word in name for word in KEYWORDS[candidate]):
                category = candidate
                break
        output.append({"group_id": gid, "name": name, "category": category,
                       "suggested": category in {"course", "activity"},
                       "reason": {"course": "课程/教学通知", "activity": "社团/活动通知", "market": "二手/交易信息", "chat": "聊天交流", "other": "未识别"}[category]})
    return _result(output, "heuristic", error)


def _result(items: list[dict[str, Any]], source: str, error: str = "") -> dict[str, Any]:
    counts = {category: 0 for category in CATEGORIES}
    for item in items:
        counts[item["category"]] += 1
    return {"ok": True, "source": source, "groups": items, "counts": counts, "error": error}


def _llm(settings: Any, groups: list[dict[str, Any]], sample: dict[str, list[str]] | None) -> list[dict[str, Any]]:
    from noticehub.ingest import codebuddy_cli
    prompt = {"groups": [{"group_id": str(g.get("group_id") or g.get("id") or ""), "name": str(g.get("group_name") or g.get("name") or ""), "sample": (sample or {}).get(str(g.get("group_id") or g.get("id") or ""), [])[:3]} for g in groups]}
    instruction = ('仅输出严格 JSON 对象 {"groups":[{"group_id":"","category":"course|activity|market|chat|other","reason":""}]}。'
                   '只按群名和样本分类，不要猜测；course/activity 建议订阅。输入：' + json.dumps(prompt, ensure_ascii=False))
    backend = str(getattr(settings, "llm_backend", "auto") or "auto").lower()
    codebuddy_error = ""
    data = None
    if backend in {"auto", "codebuddy"}:
        schema = {"type": "object", "properties": {"groups": {"type": "array", "items": {"type": "object"}}}, "required": ["groups"]}
        try:
            data = codebuddy_cli.run_codebuddy(instruction, json.dumps(schema, ensure_ascii=False), cli=getattr(settings, "codebuddy_cli", ""), timeout=settings.llm_timeout)
            if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
                raise ValueError("CodeBuddy 返回缺少 groups")
        except Exception as exc:
            if backend == "codebuddy":
                raise
            codebuddy_error = "CodeBuddy 请求失败，请检查 CLI 配置后重试"
            data = None
    if backend not in {"codebuddy"} and data is None:
        merged = []
        model = settings.dashscope_model if backend == "openai" else _local_model(settings)
        batch_groups = [groups[index:index + 12] for index in range(0, len(groups), 12)] or [[]]
        try:
            for batch in batch_groups:
                batch_prompt = {"groups": [{"group_id": str(g.get("group_id") or g.get("id") or ""), "name": str(g.get("group_name") or g.get("name") or ""), "sample": (sample or {}).get(str(g.get("group_id") or g.get("id") or ""), [])[:3]} for g in batch]}
                batch_instruction = instruction.split("输入：", 1)[0] + "输入：" + json.dumps(batch_prompt, ensure_ascii=False)
                last_error = None
                for _attempt in range(2):
                    try:
                        content = chat_completion(
                            settings,
                            [{"role": "user", "content": batch_instruction}],
                            model=model,
                            timeout=int(settings.llm_timeout),
                            min_timeout=0,
                            temperature=0,
                            max_tokens=900,
                            thinking_fallback=True,
                            response_format=_GROUP_LLM_SCHEMA,
                        )
                        parsed = parse_json(content)
                        raw_batch = parsed.get("groups") if isinstance(parsed, dict) else parsed
                        if not isinstance(raw_batch, list):
                            raise ValueError("LLM 返回缺少 groups")
                        merged.extend(raw_batch)
                        last_error = None
                        break
                    except Exception as exc:
                        last_error = exc
                if last_error is not None:
                    raise last_error
            data = {"groups": merged}
        except Exception as exc:
            raise RuntimeError(
                "%s; 本机模型请求失败，请检查模型端点或稍后重试" % codebuddy_error
                if codebuddy_error else "本机模型请求失败，请检查模型端点或稍后重试"
            ) from exc
    raw = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise ValueError("LLM 返回缺少 groups")
    by_id = {str(g.get("group_id") or g.get("id") or ""): g for g in groups}
    result = []
    for item in raw:
        gid = str(item.get("group_id") or "")
        category = str(item.get("category") or "other").lower()
        if gid not in by_id or category not in CATEGORIES:
            raise ValueError("LLM 返回非法群分类")
        g = by_id[gid]; name = str(g.get("group_name") or g.get("name") or gid)
        result.append({"group_id": gid, "name": name, "category": category, "suggested": category in {"course", "activity"}, "reason": str(item.get("reason") or "LLM 分类")})
    if len(result) != len(groups):
        raise ValueError("LLM 未覆盖全部群")
    return result


def _llm_ready(settings: Any) -> bool:
    """唯一的「AI 分类要不要跑」判据，两个入口都用它。

    只看总开关：显式指定的后端（本机 ollama、自建 OpenAI 兼容端点、codebuddy）
    不一定需要 key，不该在这里替用户判断「跑不了」。真跑不通由调用结果说话，
    失败会退回关键词分类并在 ``error`` 里写原因。
    """
    return bool(getattr(settings, "llm_enabled", False))


def suggest(settings: Any, groups: list[dict], *, sample: dict[str, list[str]] | None = None, cache_namespace: str = "qq") -> dict:
    groups = list(groups or [])
    if not _llm_ready(settings):
        return _heuristic(groups, "LLM 未启用")
    backend = str(getattr(settings, "llm_backend", "auto") or "auto").lower()
    model = str(getattr(settings, "dashscope_model", "") or "")
    if backend not in {"codebuddy", "openai"}:
        model = _local_model(settings)
    key = ((str(cache_namespace), *sorted(str(g.get("group_id") or g.get("id") or "") for g in groups)), backend, model)
    now = time.monotonic()
    with _cache_lock:
        cached = _result_cache.get(key)
        if cached and now - cached[0] < _CACHE_TTL:
            return copy.deepcopy(cached[1])
        if cached:
            _result_cache.pop(key, None)
    try:
        result = _result(_llm(settings, groups, sample), "llm", "")
        with _cache_lock:
            _result_cache[key] = (now, copy.deepcopy(result))
            while len(_result_cache) > 8:
                oldest = min(_result_cache, key=lambda item: _result_cache[item][0])
                _result_cache.pop(oldest, None)
        return result
    except Exception as exc:  # LLM is optional; group selection must never fail.
        return _heuristic(groups, str(exc))


def _source_groups(source: str, groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if source not in {"wechat", "dingtalk"}:
        raise ValueError("不支持的群组来源")
    if source == "dingtalk":
        return [{"group_id": str(g.get("cid") or ""), "group_name": str(g.get("title") or "")} for g in groups]
    return [{"group_id": str(g.get("id") or ""), "group_name": str(g.get("name") or "")} for g in groups]


def heuristic_for_source(source: str, groups: list[dict[str, Any]]) -> dict[str, Any]:
    result = _heuristic(_source_groups(source, groups))
    for item in result["groups"]:
        item["source"] = "heuristic"
    return result


def suggest_for_source(
    settings: Any,
    source: str,
    groups: list[dict[str, Any]],
    *,
    sample: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Classify one external source's groups in one shared suggestion pass."""
    normalized = _source_groups(source, list(groups or []))
    if not normalized:
        return _result([], "heuristic")
    if not _llm_ready(settings):
        result = _heuristic(normalized, "LLM 未配置，按群名关键词分类")
    else:
        result = suggest(settings, normalized, sample=sample, cache_namespace=source)
    algorithm = str(result.get("source") or "heuristic")
    for item in result["groups"]:
        item["source"] = algorithm
    return result
