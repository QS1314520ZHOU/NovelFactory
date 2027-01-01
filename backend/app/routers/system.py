"""系统总览、Agent 管理、模型管理、成本管理、系统配置、日志中心、备份与健康检查。"""
from __future__ import annotations

import asyncio
import math
import re

from datetime import timedelta
from typing import Any

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import config
from ..attribution import AGENT_LABELS, attribution_from_usage, provider_label
from ..db import Database, backup_database
from ..deps import get_db, get_worker, ok
from ..llm import health_check, probe_model
from ..netguard import validate_model_base_url
from ..security import encrypt_secret, mask_key, redact, redact_value
from ..utils import (cost_match, iso, local_date_str, local_day_start_utc,
                     local_tz_offset, new_id, now, page_args, paged,
                     relativize_path, serialize, setting_cn)
from ..worker import Worker

router = APIRouter(tags=["system"])

TASK_TYPES = [
    {"key": "market_report", "label": "市场研究报告"},
    {"key": "topic_selection", "label": "选题候选生成"},
    {"key": "plan_novel", "label": "整本策划（总编）"},
    {"key": "world_building", "label": "世界观构建"},
    {"key": "characters", "label": "人物设计"},
    {"key": "plot_plan", "label": "剧情与章节计划"},
    {"key": "scene_plan", "label": "场景计划"},
    {"key": "chapter_draft", "label": "主笔正文创作"},
    {"key": "chapter_revise", "label": "返工修订"},
    {"key": "detemplate_polish", "label": "去模板化批量润色（建议快模型）"},
    {"key": "quality_review", "label": "质量审查"},
    {"key": "originality_review", "label": "原创性审查"},
    {"key": "compliance_review", "label": "合规审查"},
    {"key": "memory_extract", "label": "记忆提取"},
    {"key": "publishing_meta", "label": "发布元数据"},
    {"key": "ops_analysis", "label": "运营分析"},
]


def public_model(m: dict) -> dict:
    d = serialize(m)
    d.pop("api_key_enc", None)
    d.pop("api_key", None)
    # 存量模型无 thinking_mode：按旧 enable_thinking 兼容口径回显
    if d.get("thinking_mode") not in ("auto", "disabled", "enabled"):
        d["thinking_mode"] = "enabled" if m.get("enable_thinking") else "auto"
    d["has_api_key"] = bool(m.get("api_key_enc"))
    d["api_key_mask"] = mask_key(token=m.get("api_key_enc")) if m.get("api_key_enc") else ""
    return d


# ==================== 健康检查 ====================
@router.get("/health")
async def health(db: Database = Depends(get_db), worker: Worker = Depends(get_worker)):
    db_ok = await db.ping()
    return ok({"status": "ok" if db_ok else "degraded", "db": {"ok": db_ok, "name": db.db_name},
               "worker": {"running": bool(worker._loop_task and not worker._loop_task.done()),
                          "last_tick_at": iso(worker.last_tick_at)},
               "auto_publish_available": False, "publish_mode": "manual_export",
               # 索引错误可能带连接串/主机信息，脱敏截断后才下发
               "index_errors": [redact(str(e))[:200]
                                for e in (db.index_errors or [])],
               "time": iso(now()), "version": "1.0.0"})


# ==================== 总览 ====================
@router.get("/dashboard/overview")
async def dashboard(db: Database = Depends(get_db), worker: Worker = Depends(get_worker)):
    ch_by_status: dict[str, int] = {}
    async for row in db.col("chapters").aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        ch_by_status[row["_id"]] = row["n"]
    task_by_status: dict[str, int] = {}
    async for row in db.col("agent_tasks").aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        task_by_status[row["_id"]] = row["n"]
    words = await db.col("chapters").aggregate([
        {"$match": {"status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}}},
        {"$group": {"_id": None, "words": {"$sum": "$word_count"}}}]).to_list(1)
    cost_all = await db.col("model_usage").aggregate([
        {"$match": cost_match()},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}, "tokens": {"$sum": "$total_tokens"}, "calls": {"$sum": 1}}}]).to_list(1)
    today_start = local_day_start_utc(0)
    cost_today = await db.col("model_usage").aggregate([
        {"$match": cost_match({"created_at": {"$gte": today_start}})},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}, "calls": {"$sum": 1}, "tokens": {"$sum": "$total_tokens"}}}]).to_list(1)
    failed_calls = await db.col("model_usage").count_documents({"success": False})
    projects = []
    async for p in db.col("projects").find({}).sort("updated_at", -1).limit(8):
        pc = await db.col("chapters").aggregate([
            {"$match": {"project_id": p["_id"]}},
            {"$group": {"_id": None, "n": {"$sum": 1}, "words": {"$sum": "$word_count"}}}]).to_list(1)
        p_cost = await db.col("model_usage").aggregate([
            {"$match": cost_match({"project_id": p["_id"]})}, {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
        projects.append({"id": p["_id"], "name": p.get("name"), "genre": p.get("genre"), "status": p.get("status"),
                         "chapters": pc[0]["n"] if pc else 0, "words": pc[0]["words"] if pc else 0,
                         "cost": round(p_cost[0]["cost"], 6) if p_cost else 0.0, "updated_at": iso(p.get("updated_at"))})
    models = [public_model(m) async for m in db.col("model_configs").find({}).sort("priority", 1)]
    recent_logs = [redact_value(serialize(l)) async for l in db.col("system_logs").find({}).sort("created_at", -1).limit(10)]
    recent_tasks = []
    async for t in db.col("agent_tasks").find({}, {"checkpoint": 0}).sort("created_at", -1).limit(8):
        item = serialize(t)
        if t.get("project_id"):
            p = await db.col("projects").find_one({"_id": t["project_id"]}, {"name": 1})
            item["project_name"] = (p or {}).get("name", "")
        recent_tasks.append(item)
    recent_chapters = []
    async for c in db.col("chapters").find({}, {"content": 0}).sort("updated_at", -1).limit(8):
        item = serialize(c)
        p = await db.col("projects").find_one({"_id": c["project_id"]}, {"name": 1})
        item["project_name"] = (p or {}).get("name", "")
        recent_chapters.append(item)
    # 近 14 天成本趋势
    days = []
    start_day = local_day_start_utc(13)
    agg = await db.col("model_usage").aggregate([
        {"$match": cost_match({"created_at": {"$gte": start_day}})},
        {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at",
                                              "timezone": local_tz_offset()}}, "cost": {"$sum": "$cost"},
                    "calls": {"$sum": 1}, "tokens": {"$sum": "$total_tokens"}}}]).to_list(30)
    by_day = {a["_id"]: a for a in agg}
    for i in range(14):
        d = local_date_str(13 - i)
        a = by_day.get(d)
        days.append({"date": d, "cost": round(a["cost"], 6) if a else 0.0, "calls": a["calls"] if a else 0,
                     "tokens": a["tokens"] if a else 0})
    return ok({
        "counts": {
            "projects": await db.col("projects").count_documents({}),
            "chapters": sum(ch_by_status.values()),
            "archived_chapters": ch_by_status.get("ARCHIVED", 0) + ch_by_status.get("PUBLISH_PENDING", 0) + ch_by_status.get("PUBLISHED", 0),
            "published_chapters": ch_by_status.get("PUBLISHED", 0),
            "pending_publish": await db.col("publishing_records").count_documents({"status": "PUBLISH_PENDING"}),
            "quarantined": ch_by_status.get("QUARANTINED", 0),
            "failed_tasks": task_by_status.get("FAILED", 0),
            "characters": await db.col("characters").count_documents({}),
            "market_entries": await db.col("market_entries").count_documents({}),
            "market_reports": await db.col("market_reports").count_documents({}),
            "topic_candidates": await db.col("topic_candidates").count_documents({}),
            "total_words": words[0]["words"] if words else 0,
        },
        "chapter_status": ch_by_status, "task_status": task_by_status,
        "cost": {"total": round(cost_all[0]["cost"], 6) if cost_all else 0.0,
                 "tokens": cost_all[0]["tokens"] if cost_all else 0, "calls": cost_all[0]["calls"] if cost_all else 0,
                 "today_cost": round(cost_today[0]["cost"], 6) if cost_today else 0.0,
                 "today_calls": cost_today[0]["calls"] if cost_today else 0,
                 "today_tokens": cost_today[0]["tokens"] if cost_today else 0,
                 "failed_calls": failed_calls},
        "projects": projects, "models": models, "recent_logs": recent_logs, "recent_tasks": recent_tasks,
        "recent_chapters": recent_chapters, "cost_trend": days,
        "worker": {"running": bool(worker._loop_task and not worker._loop_task.done()), "last_tick_at": iso(worker.last_tick_at)},
    })


# ==================== Agent 管理 ====================
@router.get("/agents")
async def list_agents(db: Database = Depends(get_db)):
    settings = await db.get_settings()
    assign = settings.get("model_assignments") or {}
    counts: dict[str, dict] = {}
    async for row in db.col("agent_runs").aggregate([
        {"$group": {"_id": "$agent", "runs": {"$sum": 1}, "cost": {"$sum": "$cost"},
                    "avg_latency": {"$avg": "$latency_ms"}, "tokens": {"$sum": {"$add": ["$prompt_tokens", "$completion_tokens"]}}}}]):
        counts[row["_id"]] = row
    task_map = {"market_researcher": ["market_report"], "topic_selector": ["topic_selection"], "chief_editor": ["plan_novel"],
                "world_builder": ["world_building"], "character_designer": ["characters"], "plot_planner": ["plot_plan"],
                "writer": ["scene_plan", "chapter_draft", "chapter_revise"], "quality_reviewer": ["quality_review"],
                "originality_reviewer": ["originality_review"], "compliance_reviewer": ["compliance_review"],
                "memory_manager": ["memory_extract"], "publishing_manager": ["publishing_meta"], "ops_analyst": ["ops_analysis"]}
    items = []
    for key, meta in config.AGENT_ROLES.items():
        c = counts.get(key, {})
        tts = task_map.get(key, [])
        items.append({"key": key, "name": meta["name"], "description": meta["description"],
                      "runs": c.get("runs", 0), "cost": round(c.get("cost", 0.0), 6), "tokens": c.get("tokens", 0),
                      "avg_latency_ms": round(c.get("avg_latency", 0) or 0), "task_types": tts,
                      "assigned_model_id": next((assign.get(t) for t in tts if assign.get(t)), None),
                      "configured_model_id": next((assign.get(t) for t in tts if assign.get(t)), None)})
    return ok({"items": items, "total": len(items)})


@router.get("/agents/runs")
async def list_agent_runs(page: int = 1, page_size: int = 15, project_id: str = "", agent: str = "",
                          status: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if agent:
        q["agent"] = agent
    if status:
        q["status"] = status
    total = await db.col("agent_runs").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for r in db.col("agent_runs").find(q).sort("created_at", -1).skip(skip).limit(limit):
        if not (r.get("model_attribution") or {}).get("model_name") and r.get("model_name"):
            r["model_attribution"] = attribution_from_usage(r, agent=r.get("agent") or "")
        # agent_runs 输入/输出/错误可能回显密钥，整行递归脱敏
        items.append(redact_value(serialize(r)))
    return ok(paged(items, total, page, page_size))


# ==================== 模型管理 ====================
class ModelIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    provider_type: Literal["openai_compatible", "anthropic"] = "openai_compatible"
    base_url: str = Field(min_length=1, max_length=4096)
    model_name: str = Field(min_length=1, max_length=200)
    api_key: str = ""
    context_length: int = Field(default=32768, ge=1024, le=2000000)
    max_output_tokens: int = Field(default=4096, ge=1, le=128000)
    input_cost_per_1k: float = Field(default=0.0, ge=0, le=1000, allow_inf_nan=False)
    output_cost_per_1k: float = Field(default=0.0, ge=0, le=1000, allow_inf_nan=False)
    # 真实模型单次 80-245s，新建模型默认超时 300s；存量模型配置不受影响
    timeout_seconds: int = Field(default=300, ge=1, le=3600)
    max_retries: int = Field(default=1, ge=0, le=5)
    enabled: bool = True
    is_default: bool = False
    priority: int = Field(default=100, ge=-100, le=1000)
    role: Literal["primary", "backup"] = "primary"
    # 思考模式：auto=mimo-* 默认关/其他不发；disabled=显式关；enabled=显式开
    thinking_mode: Literal["auto", "disabled", "enabled"] = "auto"
    # 推理强度（OpenAI 兼容 reasoning_effort）：空=不发；none 关闭思考（vLLM 类网关如 Adaption）
    reasoning_effort: Literal["", "none", "low", "medium", "high"] = ""


class ModelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    provider_type: Literal["openai_compatible", "anthropic"] | None = None
    base_url: str | None = Field(default=None, min_length=1, max_length=4096)
    model_name: str | None = Field(default=None, min_length=1, max_length=200)
    api_key: str | None = None
    clear_api_key: bool = False
    context_length: int | None = Field(default=None, ge=1024, le=2000000)
    max_output_tokens: int | None = Field(default=None, ge=1, le=128000)
    input_cost_per_1k: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)
    output_cost_per_1k: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    max_retries: int | None = Field(default=None, ge=0, le=5)
    enabled: bool | None = None
    is_default: bool | None = None
    priority: int | None = Field(default=None, ge=-100, le=1000)
    role: Literal["primary", "backup"] | None = None
    thinking_mode: Literal["auto", "disabled", "enabled"] | None = None
    reasoning_effort: Literal["", "none", "low", "medium", "high"] | None = None


class AssignIn(BaseModel):
    assignments: dict[str, str] = {}
    default_model_id: str | None = None


@router.get("/models")
async def list_models(db: Database = Depends(get_db)):
    settings = await db.get_settings()
    models = []
    async for m in db.col("model_configs").find({}).sort([("is_default", -1), ("priority", 1)]):
        pm = public_model(m)
        usage = await db.col("model_usage").aggregate([
            {"$match": cost_match({"model_config_id": m["_id"]})},
            {"$group": {"_id": None, "calls": {"$sum": 1}, "tokens": {"$sum": "$total_tokens"}, "cost": {"$sum": "$cost"}}}]).to_list(1)
        pm["usage"] = {"calls": usage[0]["calls"] if usage else 0, "tokens": usage[0]["tokens"] if usage else 0,
                       "cost": round(usage[0]["cost"], 6) if usage else 0.0}
        # 实际使用（区别于 assignments 配置分配）：含失败/备用/最近使用
        actual = await db.col("model_usage").aggregate([
            {"$match": {"model_config_id": m["_id"]}},
            {"$group": {"_id": None, "calls": {"$sum": 1},
                        "success_calls": {"$sum": {"$cond": ["$success", 1, 0]}},
                        "tokens": {"$sum": "$total_tokens"}, "cost": {"$sum": "$cost"},
                        "avg_latency_ms": {"$avg": "$latency_ms"},
                        "fallback_calls": {"$sum": {"$cond": [{"$ifNull": ["$fallback_from", False]}, 1, 0]}},
                        "last_called_at": {"$max": "$created_at"}}}]).to_list(1)
        a = actual[0] if actual else {}
        pm["actual_usage"] = {
            "calls": a.get("calls", 0), "success_calls": a.get("success_calls", 0),
            "failed_calls": a.get("calls", 0) - a.get("success_calls", 0),
            "failure_rate": round((a.get("calls", 0) - a.get("success_calls", 0)) / a["calls"], 4) if a.get("calls") else 0,
            "tokens": a.get("tokens", 0), "cost": round(a.get("cost", 0.0), 6),
            "avg_latency_ms": round(a.get("avg_latency_ms") or 0),
            "fallback_calls": a.get("fallback_calls", 0),
            "last_called_at": a.get("last_called_at")}
        pm["provider_label"] = provider_label(m.get("provider_type"))
        pm["configured_for"] = [t for t, mid in (settings.get("model_assignments") or {}).items()
                                if mid == m["_id"]]
        models.append(pm)
    return ok({"items": models, "total": len(models), "default_model_id": settings.get("default_model_id"),
               "assignments": settings.get("model_assignments") or {}, "task_types": TASK_TYPES,
               "provider_types": [{"value": "openai_compatible", "label": "OpenAI 兼容（OpenAI / Qwen / MiMo 等）"},
                                  {"value": "anthropic", "label": "Anthropic Claude 原生"}]})


@router.post("/models")
async def create_model(payload: ModelIn, db: Database = Depends(get_db)):
    if await db.col("model_configs").find_one({"name": payload.name}):
        raise HTTPException(status_code=409, detail="模型配置名称已存在")
    data = payload.model_dump()
    for _f in ("name", "model_name", "base_url"):
        data[_f] = str(data.get(_f) or "").strip()
        if not data[_f]:
            raise HTTPException(status_code=400, detail=f"{_f} 不能为空")
    api_key = data.pop("api_key", "")
    if not api_key:
        raise HTTPException(status_code=400, detail="必须填写 API Key（将以加密形式保存，不会明文返回或写入日志）")
    try:
        # 回环允许（本机 Ollama/mock）；非回环私网默认拒绝，NF_ALLOW_PRIVATE_MODEL_URL=1 放行
        await asyncio.to_thread(validate_model_base_url, data["base_url"], resolve_dns=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    doc = {"_id": new_id("model_"), **data, "api_key_enc": encrypt_secret(api_key),
           "capabilities": {"checked_at": None}, "health_status": "unknown", "health_checked_at": None,
           "created_at": now(), "updated_at": now()}
    await db.col("model_configs").insert_one(doc)
    if payload.is_default:
        await _make_default(db, doc["_id"])
    elif not await db.col("model_configs").find_one({"is_default": True}):
        await _make_default(db, doc["_id"])
    await db.log("model", f"新增模型配置「{payload.name}」（{payload.model_name}）", model_id=doc["_id"])
    return ok(public_model(await db.col("model_configs").find_one({"_id": doc["_id"]})), "模型已创建，API Key 已加密保存")


async def _make_default(db: Database, model_id: str) -> None:
    await db.col("model_configs").update_many({"_id": {"$ne": model_id}}, {"$set": {"is_default": False}})
    await db.col("model_configs").update_one({"_id": model_id}, {"$set": {"is_default": True, "enabled": True}})
    await db.set_setting("default_model_id", model_id)


@router.get("/models/assignments")
async def get_assignments(db: Database = Depends(get_db)):
    settings = await db.get_settings()
    return ok({"assignments": settings.get("model_assignments") or {}, "default_model_id": settings.get("default_model_id"),
               "task_types": TASK_TYPES})


@router.put("/models/assignments")
async def set_assignments(payload: AssignIn, db: Database = Depends(get_db)):
    valid_types = {t["key"] for t in TASK_TYPES}
    clean = {}
    for k, v in payload.assignments.items():
        if k not in valid_types:
            raise HTTPException(status_code=400, detail=f"未知任务类型：{k}")
        if v:
            if not await db.col("model_configs").find_one({"_id": v}):
                raise HTTPException(status_code=400, detail=f"模型不存在：{v}")
            clean[k] = v
    # 先全部校验（分配+默认模型）再落库，校验失败不写任何一部分
    if payload.default_model_id:
        if not await db.col("model_configs").find_one({"_id": payload.default_model_id}):
            raise HTTPException(status_code=400, detail="默认模型不存在")
    await db.set_setting("model_assignments", clean)
    if payload.default_model_id is not None:
        if payload.default_model_id:
            await _make_default(db, payload.default_model_id)
        else:
            await db.col("model_configs").update_many(
                {"is_default": True}, {"$set": {"is_default": False}})
            await db.set_setting("default_model_id", "")
    await db.log("model", "更新任务模型分配", assignments=clean)
    settings = await db.get_settings()
    return ok({"assignments": settings.get("model_assignments") or {}, "default_model_id": settings.get("default_model_id")},
              "模型分配已保存")


@router.put("/models/{model_id}")
async def update_model(model_id: str, payload: ModelUpdate, db: Database = Depends(get_db)):
    m = await db.col("model_configs").find_one({"_id": model_id})
    if not m:
        raise HTTPException(status_code=404, detail="模型配置不存在")
    data = payload.model_dump(exclude_unset=True)
    api_key = data.pop("api_key", None)
    clear_key = data.pop("clear_api_key", False)
    is_default = data.pop("is_default", None)
    updates = {k: v for k, v in data.items() if v is not None}
    for _f in ("name", "model_name", "base_url"):
        if _f in updates:
            updates[_f] = str(updates[_f]).strip()
            if not updates[_f]:
                raise HTTPException(status_code=400, detail=f"{_f} 不能为空")
    if "base_url" in updates:
        try:
            await asyncio.to_thread(validate_model_base_url, updates["base_url"], resolve_dns=True)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if "name" in updates and updates["name"] != m["name"]:
        if await db.col("model_configs").find_one({"name": updates["name"]}):
            raise HTTPException(status_code=409, detail="模型配置名称已存在")
    if api_key:
        updates["api_key_enc"] = encrypt_secret(api_key)
    if clear_key:
        updates["api_key_enc"] = ""
    if updates:
        updates["capabilities"] = {**(m.get("capabilities") or {}), "stale": True} if any(
            k in updates for k in ("base_url", "model_name", "provider_type")) else m.get("capabilities") or {}
        updates["updated_at"] = now()
        res = await db.col("model_configs").update_one({"_id": model_id}, {"$set": updates})
        if res.matched_count == 0:
            raise HTTPException(status_code=404, detail="模型配置不存在")
    if is_default is True:
        await _make_default(db, model_id)
    elif is_default is False:
        await db.col("model_configs").update_one({"_id": model_id}, {"$set": {"is_default": False}})
        settings = await db.get_settings()
        if settings.get("default_model_id") == model_id:
            await db.set_setting("default_model_id", "")
    return ok(public_model(await db.col("model_configs").find_one({"_id": model_id})), "模型配置已更新")


@router.delete("/models/{model_id}")
async def delete_model(model_id: str, db: Database = Depends(get_db)):
    m = await db.col("model_configs").find_one({"_id": model_id})
    if not m:
        raise HTTPException(status_code=404, detail="模型配置不存在")
    await db.col("model_configs").delete_one({"_id": model_id})
    settings = await db.get_settings()
    if settings.get("default_model_id") == model_id:
        await db.set_setting("default_model_id", "")
    assign = {k: v for k, v in (settings.get("model_assignments") or {}).items() if v != model_id}
    await db.set_setting("model_assignments", assign)
    await db.log("model", f"删除模型配置「{m.get('name')}」", level="WARNING")
    return ok(None, "模型配置已删除")


@router.post("/models/{model_id}/probe")
async def probe(model_id: str, db: Database = Depends(get_db)):
    m = await db.col("model_configs").find_one({"_id": model_id})
    if not m:
        raise HTTPException(status_code=404, detail="模型配置不存在")
    if not m.get("api_key_enc"):
        raise HTTPException(status_code=400, detail="该模型未配置 API Key")
    result = await probe_model(db, m)
    await db.log("model", f"能力探测「{m.get('name')}」：连通={result.get('reachable')}，JSON={result.get('supports_json_mode')}，"
                 f"工具调用={result.get('supports_tool_calls')}", level="INFO" if result.get("reachable") else "WARNING", model_id=model_id)
    # 探测消耗的 token 已在 probe_model 内按 task_type=probe 落账
    return ok(result, "能力探测完成" if result.get("reachable") else "能力探测失败，请检查地址、模型名与密钥")


@router.post("/models/{model_id}/health")
async def model_health(model_id: str, db: Database = Depends(get_db)):
    m = await db.col("model_configs").find_one({"_id": model_id})
    if not m:
        raise HTTPException(status_code=404, detail="模型配置不存在")
    if not m.get("api_key_enc"):
        raise HTTPException(status_code=400, detail="该模型未配置 API Key")
    result = await health_check(db, m)
    return ok(result, "健康检查通过" if result["healthy"] else "健康检查失败")


# ==================== 成本管理 ====================
@router.get("/costs/summary")
async def costs_summary(project_id: str = "", days: int = 30, db: Database = Depends(get_db)):
    days = max(0, min(days, 365))
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if days > 0:
        q["created_at"] = {"$gte": now() - timedelta(days=days)}
    match = {"$match": q}
    ok_match = {"$match": cost_match(q)}
    totals = await db.col("model_usage").aggregate([match, {"$group": {
        "_id": None, "calls": {"$sum": 1}, "success_calls": {"$sum": {"$cond": ["$success", 1, 0]}},
        "failed_calls": {"$sum": {"$cond": ["$success", 0, 1]}},
        "estimated_calls": {"$sum": {"$cond": [{"$eq": ["$estimated", True]}, 1, 0]}},
        "cost_unknown_calls": {"$sum": {"$cond": [{"$eq": ["$cost_unknown", True]}, 1, 0]}},
        "prompt_tokens": {"$sum": "$prompt_tokens"}, "completion_tokens": {"$sum": "$completion_tokens"},
        "total_tokens": {"$sum": "$total_tokens"}, "cost": {"$sum": "$cost"}, "avg_latency_ms": {"$avg": "$latency_ms"}}}]).to_list(1)
    t = totals[0] if totals else {}
    by_model = await db.col("model_usage").aggregate([
        match, {"$group": {"_id": {"id": "$model_config_id", "name": "$model_display_name",
                                   "model": "$model_name", "provider": "$provider_type"},
                              "calls": {"$sum": 1},
                              "success_calls": {"$sum": {"$cond": ["$success", 1, 0]}},
                              "prompt_tokens": {"$sum": "$prompt_tokens"},
                              "completion_tokens": {"$sum": "$completion_tokens"}, "total_tokens": {"$sum": "$total_tokens"},
                              "avg_latency_ms": {"$avg": "$latency_ms"},
                              "fallback_calls": {"$sum": {"$cond": [{"$ifNull": ["$fallback_from", False]}, 1, 0]}},
                              "cost": {"$sum": "$cost"}}}, {"$sort": {"cost": -1}}]).to_list(50)
    by_agent = await db.col("model_usage").aggregate([
        ok_match, {"$group": {"_id": "$agent", "calls": {"$sum": 1}, "total_tokens": {"$sum": "$total_tokens"},
                              "cost": {"$sum": "$cost"}}}, {"$sort": {"cost": -1}}]).to_list(50)
    proj_names = {p["_id"]: p.get("name") async for p in db.col("projects").find({}, {"name": 1})}
    by_project = await db.col("model_usage").aggregate([
        ok_match, {"$group": {"_id": "$project_id", "calls": {"$sum": 1}, "total_tokens": {"$sum": "$total_tokens"},
                              "cost": {"$sum": "$cost"}}}, {"$sort": {"cost": -1}}]).to_list(100)
    by_task = await db.col("model_usage").aggregate([
        ok_match, {"$group": {"_id": "$task_type", "calls": {"$sum": 1}, "total_tokens": {"$sum": "$total_tokens"},
                              "cost": {"$sum": "$cost"}}}, {"$sort": {"cost": -1}}]).to_list(50)
    n_days = 14 if days <= 0 else min(days, 60)
    start_day = local_day_start_utc(n_days - 1)
    by_day_raw = await db.col("model_usage").aggregate([
        {"$match": cost_match({**{k: v for k, v in q.items() if k != "created_at"},
                               "created_at": {"$gte": start_day}})},
        {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at",
                                              "timezone": local_tz_offset()}}, "cost": {"$sum": "$cost"},
                    "calls": {"$sum": 1}, "tokens": {"$sum": "$total_tokens"}}}]).to_list(100)
    day_map = {r["_id"]: r for r in by_day_raw}
    by_day = []
    for i in range(n_days):
        ds = local_date_str(n_days - 1 - i)
        r = day_map.get(ds)
        by_day.append({"date": ds, "cost": round(r["cost"], 6) if r else 0.0, "calls": r["calls"] if r else 0,
                       "tokens": r["tokens"] if r else 0})
    return ok({
        "range_days": days, "project_id": project_id or None,
        "totals": {"calls": t.get("calls", 0), "success_calls": t.get("success_calls", 0), "failed_calls": t.get("failed_calls", 0),
                   "estimated_calls": t.get("estimated_calls", 0),
                   "cost_unknown_calls": t.get("cost_unknown_calls", 0),
                   "prompt_tokens": t.get("prompt_tokens", 0), "completion_tokens": t.get("completion_tokens", 0),
                   "total_tokens": t.get("total_tokens", 0), "cost": round(t.get("cost", 0.0), 6),
                   "avg_latency_ms": round(t.get("avg_latency_ms", 0) or 0)},
        "by_model": [{"model_config_id": r["_id"].get("id"), "name": r["_id"].get("name"), "model_name": r["_id"].get("model"),
                      "provider_label": provider_label(r["_id"].get("provider")),
                      "calls": r["calls"], "success_calls": r.get("success_calls", 0),
                      "failed_calls": r["calls"] - r.get("success_calls", 0),
                      "failure_rate": round((r["calls"] - r.get("success_calls", 0)) / r["calls"], 4) if r["calls"] else 0,
                      "avg_latency_ms": round(r.get("avg_latency_ms") or 0),
                      "fallback_calls": r.get("fallback_calls", 0),
                      "prompt_tokens": r["prompt_tokens"], "completion_tokens": r["completion_tokens"],
                      "total_tokens": r["total_tokens"], "cost": round(r["cost"], 6)} for r in by_model],
        "by_agent": [{"agent": r["_id"], "calls": r["calls"], "total_tokens": r["total_tokens"], "cost": round(r["cost"], 6)} for r in by_agent],
        "by_project": [{"project_id": r["_id"], "project_name": proj_names.get(r["_id"], "未关联项目"), "calls": r["calls"],
                        "total_tokens": r["total_tokens"], "cost": round(r["cost"], 6)} for r in by_project],
        "by_task_type": [{"task_type": r["_id"], "calls": r["calls"], "total_tokens": r["total_tokens"], "cost": round(r["cost"], 6)} for r in by_task],
        "by_day": by_day,
        "pricing_note": ("费用按模型配置的每千词元单价 × 词元用量计算；"
                         + (f"其中 {t.get('cost_unknown_calls', 0)} 次调用模型未配置单价、"
                            "成本未知（记0不等于免费，金额上限对这部分不生效），"
                            "请在模型管理补单价；"
                            if t.get("cost_unknown_calls") else "")
                         + "失败调用拿不到真实用量时按提示长度估算并标注「估算」，汇总含估算值。"),
    })


@router.get("/costs/usage")
async def costs_usage(page: int = 1, page_size: int = 20, project_id: str = "", model_config_id: str = "",
                      task_type: str = "", agent: str = "", success: str = "", task_id: str = "",
                      db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if model_config_id:
        q["model_config_id"] = model_config_id
    if task_type:
        q["task_type"] = task_type
    if agent:
        q["agent"] = agent
    if task_id:
        q["task_id"] = task_id
    if success in ("true", "false"):
        q["success"] = success == "true"
    total = await db.col("model_usage").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for u in db.col("model_usage").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = serialize(u)
        item["model_attribution"] = serialize(attribution_from_usage(u))
        item["provider_label"] = item["model_attribution"]["provider_label"]
        item["agent_label"] = AGENT_LABELS.get(u.get("agent"), u.get("agent"))
        base_id = item.get("fallback_from")
        if base_id:
            bm = await db.col("model_configs").find_one({"_id": base_id}, {"name": 1})
            item["fallback_from_name"] = (bm or {}).get("name", base_id)
        items.append(item)
    data = paged(items, total, page, page_size)
    data["facets"] = {
        "task_types": sorted(await db.col("model_usage").distinct("task_type")),
        "agents": sorted(await db.col("model_usage").distinct("agent")),
    }
    return ok(data)


# ==================== 系统配置 ====================
class SettingsIn(BaseModel):
    values: dict[str, Any]


def _validate_settings(settings: dict, values: dict) -> dict:
    out = {}
    for k, v in values.items():
        if k == "auto_publish_enabled":
            if v:
                raise HTTPException(status_code=400, detail="未获得番茄小说平台正式授权的自动发布能力，禁止开启自动发布")
            out[k] = False
            continue
        if k == "publish_mode":
            if v != "manual_export":
                raise HTTPException(status_code=400, detail="发布模式仅支持人工发布")
            out[k] = "manual_export"
            continue
        if k == "model_assignments":
            if not isinstance(v, dict):
                raise HTTPException(status_code=400, detail="任务模型分配必须是对象")
            clean_assign = {}
            for kk, vv in v.items():
                if kk not in config.MODEL_TASK_TYPES:
                    raise HTTPException(status_code=400, detail=f"未知任务类型：{kk}")
                if vv in (None, ""):
                    continue
                if not isinstance(vv, str):
                    raise HTTPException(status_code=400,
                                        detail=f"任务模型分配 {kk} 必须是模型 ID 字符串")
                clean_assign[kk] = vv
            out[k] = clean_assign
            continue
        if k == "feedback_genre_weights":
            # dict 型配置显式校验（旧逻辑落空分支被静默丢弃）
            from ..feedback import sanitize_weights
            if not isinstance(v, dict):
                raise HTTPException(status_code=400,
                                    detail="题材权重必须是对象")
            clean_w = sanitize_weights(v)
            if len(clean_w) != len(v):
                raise HTTPException(
                    status_code=400,
                    detail="题材权重含无效项（题材名为空或权重非有限数字）")
            out[k] = clean_w
            continue
        if k == "default_model_id":
            if v is not None and not isinstance(v, str):
                raise HTTPException(status_code=400, detail="默认模型必须是模型 ID 字符串")
            out[k] = str(v or "")
            continue
        if k not in config.DEFAULT_SETTINGS and k not in ("initial_plan_chapters", "default_model_id"):
            raise HTTPException(status_code=400, detail="未知配置项，请刷新页面后重试")
        default = config.DEFAULT_SETTINGS.get(k, 0)
        try:
            if isinstance(default, bool):
                if not isinstance(v, bool):
                    raise ValueError("必须是布尔值 true/false")
                out[k] = v
            elif isinstance(default, int):
                if isinstance(v, bool) or not isinstance(v, int):
                    raise ValueError("必须是整数")
                iv = v
                if k in ("worker_concurrency",) and not 1 <= iv <= 16:
                    raise ValueError("全局并发任务数 需在 1-16 之间")
                if k in ("project_concurrency",) and not 1 <= iv <= 8:
                    raise ValueError("单项目并发任务数 需在 1-8 之间")
                if k in ("max_rework_rounds",) and not 0 <= iv <= 5:
                    raise ValueError("最大返工轮数 需在 0-5 之间")
                if k == "auto_create_min_score" and not 50 <= iv <= 100:
                    raise ValueError("自动创作最低分 需在 50-100 之间")
                if k == "auto_create_max_per_run" and not 1 <= iv <= 5:
                    raise ValueError("每轮自动创作上限 需在 1-5 之间")
                if k in ("quality_pass_score", "short_story_pass_score") and not 50 <= iv <= 100:
                    raise ValueError("质量通过分数/短故事投稿线分数 需在 50-100 之间")
                if k in ("quality_dimension_floor",) and not 0 <= iv <= 100:
                    raise ValueError("单维度最低分 需在 0-100 之间")
                if k in ("task_lease_seconds", "task_timeout_seconds") and not 10 <= iv <= 7200:
                    raise ValueError(f"{setting_cn(k)} 需在 10-7200 之间")
                if k in ("word_count_min", "rework_word_count_min") and not 100 <= iv <= 20000:
                    raise ValueError(f"{setting_cn(k)} 需在 100-20000 之间")
                if k == "word_count_max" and not 500 <= iv <= 30000:
                    raise ValueError("章节最多字数 需在 500-30000 之间")
                if k == "max_llm_calls_per_task" and not 1 <= iv <= 500:
                    raise ValueError("单任务模型调用上限 需在 1-500 之间")
                if k == "default_max_tokens" and not 256 <= iv <= 128000:
                    raise ValueError("默认最大输出长度 需在 256-128000 之间")
                if k == "backup_interval_minutes" and not 30 <= iv <= 10080:
                    raise ValueError("自动备份间隔（分钟） 需在 30-10080 之间")
                if k == "market_auto_interval_hours" and not 1 <= iv <= 720:
                    raise ValueError("市场研究间隔（小时） 需在 1-720 之间")
                if k == "toutiao_collect_interval_hours" and not 1 <= iv <= 72:
                    raise ValueError("头条采集间隔（小时） 需在 1-72 之间")
                if k == "overseas_collect_interval_hours" and not 1 <= iv <= 720:
                    raise ValueError("海外采集间隔（小时） 需在 1-720 之间")
                if k == "initial_plan_chapters" and not 0 <= iv <= 1000:
                    raise ValueError("初始计划章节数 需在 0-1000 之间")
                if k == "score_guard_decline_chapters" and not 2 <= iv <= 10:
                    raise ValueError("守卫连降章数 需在 2-10 之间")
                if k == "score_guard_mean_window" and not 2 <= iv <= 20:
                    raise ValueError("守卫均分窗口 需在 2-20 之间")
                if k == "score_guard_observation_chapters" and not 1 <= iv <= 10:
                    raise ValueError("守卫观察章数 需在 1-10 之间")
                out[k] = iv
            elif isinstance(default, float):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError("必须是数字")
                fv = float(v)
                if not math.isfinite(fv):
                    raise ValueError("必须是有限数字（不能为 NaN/Infinity）")
                if fv < 0:
                    raise ValueError(f"{setting_cn(k)}不能为负数")
                if k in ("originality_internal_threshold",
                         "originality_cross_threshold") and fv > 1:
                    raise ValueError(f"{setting_cn(k)} 需在 0-1 之间")
                if k == "word_count_tolerance_ratio" and not 1.0 <= fv <= 1.5:
                    raise ValueError("字数容忍倍率 需在 1.0-1.5 之间")
                if k == "word_count_split_ratio" and not 1.2 <= fv <= 3.0:
                    raise ValueError("严重超量拆章倍率 需在 1.2-3.0 之间")
                if k == "default_temperature" and fv > 2:
                    raise ValueError("默认温度 需在 0-2 之间")
                if k == "score_guard_mean_drop_threshold" and not 0.5 <= fv <= 20:
                    raise ValueError("守卫均分下降阈值 需在 0.5-20 之间")
                out[k] = fv
            elif isinstance(default, list):
                if not isinstance(v, list) or len(v) > 20:
                    raise ValueError("必须是最多 20 项的列表")
                clean_list = []
                for item in v:
                    if not isinstance(item, str) or not item.strip() or len(item.strip()) > 30:
                        raise ValueError("每项必须是非空且不超过 30 字的文本")
                    if item.strip() not in clean_list:
                        clean_list.append(item.strip())
                out[k] = clean_list
            elif isinstance(default, str):
                if not isinstance(v, str):
                    raise ValueError("必须是文本")
                out[k] = v
            else:
                raise ValueError("该配置项不支持直接修改")
        except (TypeError, ValueError) as e:
            raise HTTPException(status_code=400, detail=f"配置项「{setting_cn(k)}」无效：{e}")
    merged = {**settings, **out}
    if int(merged.get("word_count_max") or 0) < int(merged.get("word_count_min") or 0):
        raise HTTPException(status_code=400, detail="章节最多字数不能小于章节最少字数")
    if float(merged.get("word_count_split_ratio") or 1.5) <= float(
            merged.get("word_count_tolerance_ratio") or 1.15):
        raise HTTPException(status_code=400, detail="严重超量拆章倍率必须大于字数容忍倍率")
    if int(merged.get("rework_word_count_min") or 0) > \
            int(merged.get("word_count_max") or 0) * float(
                merged.get("word_count_tolerance_ratio") or 1.15):
        raise HTTPException(status_code=400,
                            detail="返工最少字数不能超过章节最多字数×容忍倍率")
    return out


@router.get("/settings")
async def get_settings(db: Database = Depends(get_db)):
    s = await db.get_settings()
    models = [{"id": m["_id"], "name": m.get("name"), "model_name": m.get("model_name"), "enabled": m.get("enabled"),
               "is_default": m.get("is_default")} async for m in db.col("model_configs").find({})]
    return ok({"settings": s, "models": models, "task_types": TASK_TYPES, "agents": config.AGENT_ROLES,
               "publish_policy": {"auto_publish_available": False, "mode": "manual_export",
                                  "note": "仅支持生成发布包与人工回填发布结果；不提供任何非官方自动发布能力。"},
               "paths": {"data_dir": relativize_path(str(config.DATA_DIR)),
                         "archive_dir": relativize_path(str(config.ARCHIVE_DIR)),
                         "export_dir": relativize_path(str(config.EXPORT_DIR)),
                         "package_dir": relativize_path(str(config.PACKAGE_DIR)),
                         "backup_dir": relativize_path(str(config.BACKUP_DIR))}})


@router.put("/settings")
async def put_settings(payload: SettingsIn, db: Database = Depends(get_db)):
    current = await db.get_settings()
    clean = _validate_settings(current, payload.values)
    # 分配/默认模型存在性先全部校验，再落库任何一项
    for kk, vv in (clean.get("model_assignments") or {}).items():
        if not await db.col("model_configs").find_one({"_id": vv}):
            raise HTTPException(status_code=400, detail=f"模型不存在：{vv}")
    if clean.get("default_model_id"):
        if not await db.col("model_configs").find_one({"_id": clean["default_model_id"]}):
            raise HTTPException(status_code=400, detail="默认模型不存在")
    for k, v in clean.items():
        if k == "default_model_id":
            continue
        await db.set_setting(k, v)
    if "default_model_id" in clean:
        if clean["default_model_id"]:
            await _make_default(db, clean["default_model_id"])
        else:
            await db.col("model_configs").update_many(
                {"is_default": True}, {"$set": {"is_default": False}})
            await db.set_setting("default_model_id", "")
    await db.log("settings", f"更新系统配置：{', '.join(clean.keys())}")
    if clean.get("auto_create_from_topics"):
        from ..auto_create import maybe_auto_create
        try:
            await maybe_auto_create(db)
        except Exception as e:  # noqa: BLE001 - 自动创作失败不回滚已保存配置
            await db.log("settings", f"自动选题并创作触发失败：{str(e)[:200]}",
                         level="WARNING")
    return ok(await db.get_settings(), "系统配置已保存")


# ==================== 日志中心 ====================
@router.get("/logs")
async def list_logs(page: int = 1, page_size: int = 25, category: str = "", level: str = "",
                    project_id: str = "", search: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if category:
        q["category"] = category
    if level:
        q["level"] = level
    if project_id:
        q["project_id"] = project_id
    if search:
        q["message"] = {"$regex": re.escape(search), "$options": "i"}
    total = await db.col("system_logs").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [redact_value(serialize(l)) async for l in db.col("system_logs").find(q).sort("created_at", -1).skip(skip).limit(limit)]
    data = paged(items, total, page, page_size)
    data["facets"] = {"categories": sorted(await db.col("system_logs").distinct("category")), "levels": ["INFO", "WARNING", "ERROR"]}
    return ok(data)


@router.get("/logs/transitions")
async def list_transitions(page: int = 1, page_size: int = 25, task_id: str = "", project_id: str = "",
                           db: Database = Depends(get_db)):
    q: dict = {}
    if task_id:
        q["task_id"] = task_id
    if project_id:
        q["project_id"] = project_id
    total = await db.col("task_logs").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [serialize(l) async for l in db.col("task_logs").find(q).sort("created_at", -1).skip(skip).limit(limit)]
    return ok(paged(items, total, page, page_size))


# ==================== 备份 ====================
@router.post("/system/backups")
async def create_backup(db: Database = Depends(get_db)):
    res = await backup_database(db)
    await db.log("backup", f"创建数据库备份：{res['documents']} 条文档，{res['size_bytes']} 字节")
    if isinstance(res, dict) and res.get("path"):
        res = {**res, "path": relativize_path(str(res["path"]))}
    return ok(res, "备份已创建")


class RestoreIn(BaseModel):
    filename: str
    confirm: bool = False


@router.post("/system/backups/restore")
async def restore_backup(payload: RestoreIn, db: Database = Depends(get_db)):
    """正式恢复入口：整库替换（manifest 校验 + staging + 回滚保护）。"""
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="恢复将整库替换现有数据，必须 confirm=true")
    name = payload.filename.strip()
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(status_code=400, detail="备份文件名不合法")
    backup_path = config.BACKUP_DIR / name
    if backup_path.is_file():
        import os as _os
        try:
            cap = int(_os.environ.get("NF_RESTORE_MAX_BYTES",
                                      str(512 * 1024 * 1024)))
        except ValueError:
            cap = 512 * 1024 * 1024
        if backup_path.stat().st_size > cap:
            raise HTTPException(
                status_code=400,
                detail=f"备份文件过大（上限 {cap // (1024 * 1024)}MB），"
                       "拒绝恢复以防撑爆内存")
    from ..db import restore_database
    try:
        res = await restore_database(db, backup_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await db.log("backup", f"数据库已从备份恢复：{name}（{res['documents']} 条文档）",
                 level="WARNING")
    return ok(res, "数据库已恢复")


@router.post("/system/secret/rotate")
async def rotate_secret(db: Database = Depends(get_db)):
    """密钥轮换重加密：把全部模型 api_key_enc 重加密为当前第一把主密钥。

    轮换流程：NF_SECRET_KEY 设为「新key,旧key」重启 -> 调本接口 ->
    确认后去掉旧 key。MultiFernet 解密兼容旧 key，rotate 后只剩新 key。
    """
    from ..security import rotate_secret_value
    rotated = 0
    async for m in db.col("model_configs").find({}):
        enc = m.get("api_key_enc")
        if not enc:
            continue
        try:
            new_enc = rotate_secret_value(enc)
        except Exception:
            raise HTTPException(status_code=400,
                                detail=f"模型「{m.get('name')}」密钥无法解密，轮换中止")
        await db.col("model_configs").update_one(
            {"_id": m["_id"], "api_key_enc": enc},
            {"$set": {"api_key_enc": new_enc, "updated_at": now()}})
        rotated += 1
    await db.log("security", f"密钥轮换重加密完成：{rotated} 个模型密钥", level="WARNING")
    return ok({"rotated": rotated}, "密钥轮换重加密完成")


@router.get("/system/backups")
async def list_backups():
    files = []
    for f in sorted(config.BACKUP_DIR.glob("novel_factory_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = f.stat()
        files.append({"name": f.name, "size_bytes": st.st_size, "created_at": iso(__import__("datetime").datetime.fromtimestamp(st.st_mtime, tz=__import__("datetime").timezone.utc))})
    return ok({"items": files, "total": len(files),
               "backup_dir": relativize_path(str(config.BACKUP_DIR))})
