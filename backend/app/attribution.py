"""模型归属（哪个 AI 写/审的）：统一结构、合并多调用、存量推导。

归属只存元数据区（版本/审查/任务/报告等文档字段），绝不写入正文、
复制文本、发布包/投稿包正文。推导不出标 recorded=False「未记录」，
不编造。
"""
from __future__ import annotations

from datetime import datetime, timedelta

AGENT_LABELS = {
    "market_researcher": "市场研究", "topic_selector": "选题策划",
    "chief_editor": "总编", "world_builder": "世界观设计",
    "character_designer": "人物设计", "plot_planner": "剧情规划",
    "writer": "主笔", "quality_reviewer": "质量审查",
    "originality_reviewer": "原创性审查", "compliance_reviewer": "合规审查",
    "memory_manager": "记忆管理", "publishing_manager": "发布管理",
    "ops_analyst": "运营分析",
}

PROVIDER_LABELS = {
    "openai_compatible": "OpenAI 兼容接口",
    "anthropic": "Anthropic 接口",
}

THINKING_LABELS = {
    "disabled": "关闭思考", "enabled": "开启思考",
    "auto": "自动", None: "默认（未下发）", "": "默认（未下发）",
}


def provider_label(provider_type: str | None) -> str:
    return PROVIDER_LABELS.get(provider_type or "openai_compatible",
                               provider_type or "OpenAI 兼容接口")


def _num(v, default=0):
    try:
        return type(default)(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def attribution_from_result(res: dict | None, *, agent: str,
                            task_type: str | None = None,
                            stage: str | None = None) -> dict:
    """call_llm/call_json 返回 -> 单次调用归属。res 可带 _calls 多调用列表。"""
    res = res or {}
    calls = res.get("_calls") or res.get("calls")
    if isinstance(calls, list) and len(calls) > 1:
        return merge_attributions(
            [attribution_from_result(c, agent=agent, task_type=task_type,
                                     stage=stage) for c in calls],
            agent=agent, task_type=task_type, stage=stage)
    usage = res.get("usage") or {}
    prompt = _num(usage.get("prompt_tokens", res.get("prompt_tokens")), 0)
    completion = _num(usage.get("completion_tokens",
                                res.get("completion_tokens")), 0)
    model_name = res.get("model_name")
    fallback_used = bool(res.get("is_fallback") or res.get("fallback_from"))
    thinking = res.get("thinking_mode")
    return {
        "agent": agent, "agent_label": AGENT_LABELS.get(agent, agent),
        "task_type": task_type, "stage": stage,
        "model_name": model_name,
        "model_display_name": res.get("model_display_name"),
        "provider_type": res.get("provider_type", "openai_compatible"),
        "provider_label": provider_label(res.get("provider_type")),
        "model_config_id": res.get("model_config_id"),
        "call_id": res.get("call_id"),
        "call_ids": [res["call_id"]] if res.get("call_id") else [],
        "models": ([{"model_name": model_name,
                     "model_display_name": res.get("model_display_name"),
                     "provider_label": provider_label(res.get("provider_type")),
                     "fallback_used": fallback_used,
                     "call_id": res.get("call_id")}] if model_name else []),
        "model_names": [model_name] if model_name else [],
        "fallback_used": fallback_used,
        "fallback_from": res.get("fallback_from"),
        "fallback_from_name": res.get("fallback_from_name"),
        "attempts": _num(res.get("attempts", res.get("attempt", 1)), 1),
        "thinking_mode": thinking,
        "thinking_label": THINKING_LABELS.get(thinking, str(thinking)),
        "reasoning_effort": res.get("reasoning_effort"),
        "thinking_downgraded": bool(res.get("thinking_downgraded")),
        "prompt_tokens": prompt, "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "latency_ms": res.get("latency_ms"),
        "cost": float(res.get("cost") or 0),
        "estimated": bool(res.get("estimated")),
        "called_at": res.get("called_at"),
        "derived": False, "recorded": bool(model_name),
    }


def merge_attributions(items: list[dict], *, agent: str,
                       task_type: str | None = None,
                       stage: str | None = None) -> dict:
    """多调用（续写/分段/分片审查）合并：模型全列、token/费用/耗时求和。"""
    items = [i for i in items if isinstance(i, dict)]
    if not items:
        return unknown_attribution(agent=agent, task_type=task_type, stage=stage)
    if len(items) == 1:
        return items[0]
    models, names, call_ids = [], [], []
    for i in items:
        for m in i.get("models") or []:
            models.append(m)
            if m.get("model_name") and m["model_name"] not in names:
                names.append(m["model_name"])
        call_ids.extend(i.get("call_ids") or
                        ([i["call_id"]] if i.get("call_id") else []))
    last = items[-1]
    return {
        "agent": agent, "agent_label": AGENT_LABELS.get(agent, agent),
        "task_type": task_type, "stage": stage,
        "model_name": names[-1] if names else None,
        "model_display_name": last.get("model_display_name"),
        "provider_type": last.get("provider_type", "openai_compatible"),
        "provider_label": last.get("provider_label") or provider_label(None),
        "model_config_id": last.get("model_config_id"),
        "call_id": call_ids[-1] if call_ids else None,
        "call_ids": call_ids, "models": models, "model_names": names,
        "fallback_used": any(i.get("fallback_used") for i in items),
        "fallback_from": next((i.get("fallback_from") for i in items
                               if i.get("fallback_from")), None),
        "fallback_from_name": next((i.get("fallback_from_name") for i in items
                                    if i.get("fallback_from_name")), None),
        "attempts": sum(_num(i.get("attempts", 1), 1) for i in items),
        "call_count": len(items),
        "thinking_mode": last.get("thinking_mode"),
        "thinking_label": last.get("thinking_label"),
        "reasoning_effort": last.get("reasoning_effort"),
        "thinking_downgraded": any(i.get("thinking_downgraded") for i in items),
        "prompt_tokens": sum(_num(i.get("prompt_tokens"), 0) for i in items),
        "completion_tokens": sum(_num(i.get("completion_tokens"), 0)
                                 for i in items),
        "total_tokens": sum(_num(i.get("total_tokens"), 0) for i in items),
        "latency_ms": sum(_num(i.get("latency_ms"), 0) for i in items),
        "cost": round(sum(float(i.get("cost") or 0) for i in items), 6),
        "estimated": any(i.get("estimated") for i in items),
        "called_at": last.get("called_at"),
        "derived": any(i.get("derived") for i in items),
        "recorded": bool(names),
    }


def unknown_attribution(*, agent: str, task_type: str | None = None,
                        stage: str | None = None) -> dict:
    return {
        "agent": agent, "agent_label": AGENT_LABELS.get(agent, agent),
        "task_type": task_type, "stage": stage, "model_name": None,
        "model_display_name": None, "provider_type": None,
        "provider_label": None, "model_config_id": None, "call_id": None,
        "call_ids": [], "models": [], "model_names": [],
        "fallback_used": False, "fallback_from": None,
        "fallback_from_name": None, "attempts": 0, "thinking_mode": None,
        "thinking_label": None, "reasoning_effort": None,
        "thinking_downgraded": False, "prompt_tokens": 0,
        "completion_tokens": 0, "total_tokens": 0, "latency_ms": None,
        "cost": 0.0, "estimated": False, "called_at": None,
        "derived": False, "recorded": False,
    }


def attribution_from_usage(row: dict, *, agent: str | None = None,
                           task_type: str | None = None,
                           stage: str | None = None) -> dict:
    """model_usage 行 -> 归属（存量推导，derived=True）。"""
    res = {
        "model_name": row.get("model_name"),
        "model_display_name": row.get("model_display_name"),
        "provider_type": row.get("provider_type", "openai_compatible"),
        "model_config_id": row.get("model_config_id"),
        "call_id": row.get("call_id") or row.get("_id"),
        "fallback_from": row.get("fallback_from"),
        "fallback_from_name": row.get("fallback_from_name"),
        "is_fallback": bool(row.get("is_fallback") or row.get("fallback_from")),
        "attempts": row.get("attempt", 1),
        "thinking_mode": row.get("thinking_mode"),
        "reasoning_effort": row.get("reasoning_effort"),
        "thinking_downgraded": row.get("thinking_downgraded"),
        "usage": {"prompt_tokens": row.get("prompt_tokens", 0),
                  "completion_tokens": row.get("completion_tokens", 0)},
        "latency_ms": row.get("latency_ms"), "cost": row.get("cost", 0),
        "estimated": row.get("estimated"),
        "called_at": row.get("created_at"),
    }
    out = attribution_from_result(
        res, agent=agent or row.get("agent") or "",
        task_type=task_type or row.get("task_type"), stage=stage)
    out["derived"] = True
    return out


def normalize_attribution(raw, *, agent: str, task_type: str | None = None,
                          stage: str | None = None) -> dict:
    """已有归属/旧 model 字段 -> 统一形状；无记录返回未记录。"""
    if isinstance(raw, dict) and raw.get("model_name"):
        if "agent_label" in raw and "model_names" in raw:
            return raw
        # 旧 reviews.model {model_config_id, model_name, call_id}
        out = attribution_from_result(raw, agent=agent, task_type=task_type,
                                      stage=stage)
        out["derived"] = bool(raw.get("derived"))
        return out
    return unknown_attribution(agent=agent, task_type=task_type, stage=stage)


async def derive_attribution(db, *, agent: str,
                             task_type: str | None = None,
                             task_types: list[str] | None = None,
                             task_id: str | None = None,
                             project_id: str | None = None,
                             before=None, stage: str | None = None) -> dict:
    """存量推导：按 task_id（优先）或 project_id + agent/task_type +
    时间（before 之前最近一次成功调用）找 model_usage。找不到标未记录。"""
    types = task_types or ([task_type] if task_type else [])
    base: dict = {"success": True, "agent": agent}
    if types:
        base["task_type"] = {"$in": types}
    queries = []
    if task_id:
        queries.append({**base, "task_id": task_id})
    if project_id:
        q = {**base, "project_id": project_id}
        if isinstance(before, datetime):
            q["created_at"] = {"$lte": before + timedelta(minutes=5)}
        queries.append(q)
    for q in queries:
        rows = [r async for r in db.col("model_usage").find(q)
                .sort("created_at", -1).limit(20)]
        if not rows:
            continue
        if isinstance(before, datetime) and task_id:
            past = [r for r in rows if isinstance(r.get("created_at"), datetime)
                    and r["created_at"] <= before + timedelta(minutes=5)]
            row = past[0] if past else rows[-1]
        else:
            row = rows[0]
        return attribution_from_usage(row, agent=agent,
                                      task_type=task_type, stage=stage)
    return unknown_attribution(agent=agent, task_type=task_type, stage=stage)


async def model_summary(db, *, task_id: str | None = None,
                        project_id: str | None = None) -> list[dict]:
    """按模型汇总调用次数/token/费用/平均耗时/失败率（任务/项目/短故事）。"""
    match: dict = {}
    if task_id:
        match["task_id"] = task_id
    elif project_id:
        match["project_id"] = project_id
    else:
        return []
    rows = await db.col("model_usage").aggregate([
        {"$match": match},
        {"$group": {
            "_id": {"model_name": "$model_name",
                    "provider_type": "$provider_type"},
            "calls": {"$sum": 1},
            "success_calls": {"$sum": {"$cond": ["$success", 1, 0]}},
            "prompt_tokens": {"$sum": "$prompt_tokens"},
            "completion_tokens": {"$sum": "$completion_tokens"},
            "total_tokens": {"$sum": "$total_tokens"},
            "cost": {"$sum": "$cost"},
            "avg_latency_ms": {"$avg": "$latency_ms"},
            "fallback_calls": {"$sum": {"$cond": [
                {"$ifNull": ["$fallback_from", False]}, 1, 0]}},
            "last_called_at": {"$max": "$created_at"},
        }},
        {"$sort": {"calls": -1}},
    ]).to_list(100)
    out = []
    for r in rows:
        calls = int(r.get("calls") or 0)
        success = int(r.get("success_calls") or 0)
        out.append({
            "model_name": (r.get("_id") or {}).get("model_name"),
            "provider_type": (r.get("_id") or {}).get("provider_type"),
            "provider_label": provider_label(
                (r.get("_id") or {}).get("provider_type")),
            "calls": calls, "success_calls": success,
            "failed_calls": calls - success,
            "failure_rate": round((calls - success) / calls, 4) if calls else 0,
            "prompt_tokens": int(r.get("prompt_tokens") or 0),
            "completion_tokens": int(r.get("completion_tokens") or 0),
            "total_tokens": int(r.get("total_tokens") or 0),
            "cost": round(float(r.get("cost") or 0), 6),
            "avg_latency_ms": round(float(r.get("avg_latency_ms") or 0), 1),
            "fallback_calls": int(r.get("fallback_calls") or 0),
            "last_called_at": r.get("last_called_at"),
        })
    return out


async def ensure_attribution(db, doc: dict, *, agent: str,
                             task_type: str | None = None,
                             task_types: list[str] | None = None,
                             stage: str | None = None) -> dict:
    """文档已有归属则规范化；没有则按 task_id/项目+时间从用量推导。"""
    raw = (doc or {}).get("model_attribution")
    if isinstance(raw, dict) and raw.get("model_name"):
        return normalize_attribution(raw, agent=agent, task_type=task_type,
                                     stage=stage)
    legacy_model = (doc or {}).get("model")
    if isinstance(legacy_model, dict) and legacy_model.get("model_name"):
        return normalize_attribution(legacy_model, agent=agent,
                                     task_type=task_type, stage=stage)
    return await derive_attribution(
        db, agent=agent, task_type=task_type, task_types=task_types,
        task_id=(doc or {}).get("task_id"),
        project_id=(doc or {}).get("project_id") or (doc or {}).get("story_id"),
        before=(doc or {}).get("created_at"), stage=stage)
