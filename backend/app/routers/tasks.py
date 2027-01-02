"""任务中心：任务列表、暂停、恢复、重试、取消、状态变更日志、手动调度的通用入口。"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..attribution import attribution_from_usage, model_summary
from ..db import Database, TASK_STATES
from ..deps import get_db, ok
from .. import short_story as short_story_mod
from .. import toutiao as tt
from ..production import cancel_split_children, enqueue_task, validate_task_payload
from ..utils import now, page_args, paged, serialize, status_cn

router = APIRouter(prefix="/tasks", tags=["tasks"])
ACTIVE = ["PENDING", "RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED", "PUBLISH_PENDING"]
# 可暂停/取消的“进行中”状态；write_chapter 的 APPROVED/ARCHIVED 执行未结束，同样可暂停/取消
IN_PROGRESS = ["PENDING", "RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED"]


class TaskCreate(BaseModel):
    project_id: str | None = None
    task_type: str
    payload: dict = {}
    priority: int = 5
    idempotency_key: str | None = None


@router.get("")
async def list_tasks(page: int = 1, page_size: int = 15, project_id: str = "", status: str = "",
                     task_type: str = "", search: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if status:
        q["status"] = status
    if task_type:
        q["task_type"] = task_type
    if search:
        q["$or"] = [{"_id": {"$regex": re.escape(search), "$options": "i"}}, {"error": {"$regex": re.escape(search), "$options": "i"}}]
    total = await db.col("agent_tasks").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for t in db.col("agent_tasks").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = serialize(t)
        if t.get("project_id"):
            p = await db.col("projects").find_one({"_id": t["project_id"]}, {"name": 1})
            if p:
                item["project_name"] = p.get("name", "")
            elif t.get("task_type") == "write_short_story":
                st = await db.col("short_stories").find_one(
                    {"_id": t["project_id"]}, {"title": 1})
                item["project_name"] = (st or {}).get("title", "")
                item["short_story_title"] = item["project_name"]
        items.append(item)
    status_counts = {}
    async for row in db.col("agent_tasks").aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        status_counts[row["_id"]] = row["n"]
    data = paged(items, total, page, page_size)
    data["status_counts"] = status_counts
    data["states"] = TASK_STATES
    return ok(data)


@router.post("")
async def create_task(payload: TaskCreate, db: Database = Depends(get_db)):
    if payload.task_type not in ("write_chapter", "plan_novel",
                                 "publish_prepare", "write_short_story"):
        raise HTTPException(status_code=400, detail="任务类型仅支持章节生产、整本策划、发布包准备、短故事生产")
    if not payload.project_id:
        raise HTTPException(status_code=400, detail="该任务类型需要指定项目/短故事")
    if payload.task_type == "write_short_story":
        story_id = (payload.payload or {}).get("story_id") or payload.project_id
        story = await db.col("short_stories").find_one({"_id": story_id})
        if not story:
            raise HTTPException(status_code=404, detail="短故事不存在")
        # 存量热点误建稿不许经任务接口直建续产，请迁移到头条模块
        hotspot = short_story_mod.is_hotspot_miscreated(story)
        if not hotspot and story.get("topic_candidate_id"):
            cand = await db.col("topic_candidates").find_one(
                {"_id": story["topic_candidate_id"]})
            hotspot = tt.is_hotspot_candidate(cand)
        if hotspot:
            raise HTTPException(
                status_code=400,
                detail="这篇是新闻热点误建的短故事，不能再生成续产；"
                       "请迁移到头条模块写微头条/文章")
        payload.project_id = story_id
        payload.payload = {**(payload.payload or {}), "story_id": story_id}
    elif not await db.col("projects").find_one({"_id": payload.project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    try:
        clean_payload = validate_task_payload(payload.task_type, payload.payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not isinstance(payload.priority, int) or isinstance(payload.priority, bool) \
            or not -100 <= payload.priority <= 1000:
        raise HTTPException(status_code=400, detail="priority 需在 -100 到 1000 之间")
    try:
        task, created = await enqueue_task(db, payload.project_id, payload.task_type, clean_payload,
                                           priority=payload.priority, idempotency_key=payload.idempotency_key)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return ok({"task": serialize(task), "created": created}, "任务已创建" if created else "已存在相同幂等键任务")


@router.get("/{task_id}")
async def get_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    data = serialize(t)
    data["logs"] = [serialize(l) async for l in db.col("task_logs").find({"task_id": task_id}).sort("created_at", 1)]
    runs = [r async for r in db.col("agent_runs").find({"task_id": task_id}).sort("created_at", 1)]
    for r in runs:
        if not (r.get("model_attribution") or {}).get("model_name") and r.get("model_name"):
            r["model_attribution"] = attribution_from_usage(
                {**r, "call_id": r.get("call_id")}, agent=r.get("agent") or "")
    data["runs"] = serialize(runs)
    calls = [u async for u in db.col("model_usage").find({"task_id": task_id}).sort("created_at", 1)]
    for u in calls:
        u["model_attribution"] = attribution_from_usage(u)
        u["provider_label"] = u["model_attribution"]["provider_label"]
        u["fallback_used"] = u["model_attribution"]["fallback_used"]
    data["llm_calls"] = serialize(calls)
    data["model_summary"] = serialize(await model_summary(db, task_id=task_id))
    data["model_composition"] = data["model_summary"]
    return ok(data)


@router.get("/{task_id}/logs")
async def task_logs(task_id: str, db: Database = Depends(get_db)):
    items = [serialize(l) async for l in db.col("task_logs").find({"task_id": task_id}).sort("created_at", 1)]
    return ok({"items": items, "total": len(items)})


@router.post("/{task_id}/pause")
async def pause_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    if t["status"] not in IN_PROGRESS:
        raise HTTPException(status_code=409, detail=f"当前状态为{status_cn(t['status'])}，不可暂停（仅进行中的任务可暂停）")
    if t.get("paused"):
        return ok(serialize(t), "任务已处于暂停状态")
    res = await db.col("agent_tasks").update_one(
        {"_id": task_id, "status": {"$in": IN_PROGRESS}},
        {"$set": {"paused": True, "updated_at": now()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=409, detail="任务状态已变化，无法暂停")
    if t["status"] == "PENDING":
        await db.log("task", "任务已暂停", project_id=t.get("project_id"), task_id=task_id)
    else:
        await db.log("task", "已请求暂停，任务将在当前阶段检查点暂停", project_id=t.get("project_id"), task_id=task_id)
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "暂停请求已记录")


@router.post("/{task_id}/resume")
async def resume_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    if t["status"] == "QUARANTINED":
        raise HTTPException(status_code=409, detail="合规隔离的任务不能恢复，请人工处理合规问题")
    if t["status"] not in ("FAILED", "PENDING") and not t.get("paused"):
        raise HTTPException(status_code=409, detail=f"当前状态为{status_cn(t['status'])}，无需恢复")
    updated = {"paused": False, "cancel_requested": False, "updated_at": now()}
    if t["status"] == "FAILED":
        # resume 与 retry 同口径：开新调用预算窗口，否则达上限的任务
        # 恢复后立刻再次达上限、无法继续
        updated.update({"status": "PENDING", "attempts": 0,
                        "call_budget_started_at": now(),
                        "error": None, "finished_at": None,
                        "locked_by": None, "execution_token": None,
                        "lease_expires_at": None})
    elif t["status"] == "PENDING":
        # 清陈旧锁/令牌，避免恢复后被旧租约挡住领取
        updated.update({"locked_by": None, "execution_token": None,
                        "lease_expires_at": None})
    elif t.get("paused"):
        # RUNNING+paused 但无活执行体（重启后僵尸租约）：只清 paused
        # 永远没人执行、点续跑无反应。回 PENDING 清锁重新领取；
        # 租约仍活则只解暂停，活执行体在章间检查点继续。
        lease = t.get("lease_expires_at")
        if not t.get("locked_by") or not lease or lease <= now():
            updated.update({"status": "PENDING", "attempts": 0,
                            "locked_by": None, "execution_token": None,
                            "lease_expires_at": None, "error": None,
                            "finished_at": None})
    # CAS 带读到的 paused/cancel 快照：恢复请求之后新到的暂停/取消不被覆盖
    _cas = {"_id": task_id, "status": t["status"]}
    for _f in ("paused", "cancel_requested"):
        _cas[_f] = t[_f] if _f in t else {"$exists": False}
    res = await db.col("agent_tasks").update_one(_cas, {"$set": updated})
    if res.matched_count == 0:
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    if updated.get("status") == "PENDING":
        await db.col("task_logs").insert_one({"_id": "tlog_" + __import__("uuid").uuid4().hex, "task_id": task_id,
                                              "project_id": t.get("project_id"), "from_status": t["status"],
                                              "to_status": "PENDING", "reason": "恢复任务，从断点继续", "created_at": now()})
    await db.log("task", "任务已恢复", project_id=t.get("project_id"), task_id=task_id)
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "任务已恢复，将从断点继续")


@router.post("/{task_id}/retry")
async def retry_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    if t["status"] == "QUARANTINED":
        raise HTTPException(status_code=409, detail="合规隔离的任务不能重试")
    if t["status"] in ("PUBLISH_PENDING", "PUBLISHED"):
        raise HTTPException(status_code=409, detail=f"当前状态为{status_cn(t['status'])}，不可重试")
    lease = t.get("lease_expires_at")
    if t.get("locked_by") and lease and lease > now():
        raise HTTPException(status_code=409,
                            detail="任务仍在执行中（租约有效），不能重试以免重复执行；请先暂停并等待检查点")
    ok_transition = await db.transition_task(t, "PENDING", "人工重试任务（保留检查点）", extra_set={
        "paused": False, "attempts": 0, "cancel_requested": False, "error": None,
        # 重试开新调用预算窗口（历史用量保留），从断点续不从头烧
        "call_budget_started_at": now(),
        "locked_by": None, "execution_token": None, "lease_expires_at": None,
        "finished_at": None},
        expect={"status": t["status"], "locked_by": t.get("locked_by")})
    if not ok_transition:
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "任务已重置为 PENDING，将从断点继续")


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    if t["status"] not in IN_PROGRESS:
        raise HTTPException(status_code=409, detail=f"当前状态为{status_cn(t['status'])}，不可取消")
    if t["status"] == "PENDING":
        done = await db.transition_task(
            t, "FAILED", "用户取消任务",
            extra_set={"error": "用户取消任务", "cancel_requested": True,
                       "locked_by": None, "execution_token": None,
                       "lease_expires_at": None, "finished_at": now()},
            expect={"status": "PENDING"})
        if done:
            await cancel_split_children(db, task_id)
            # 取消后章节收尾：未归档/未隔离章节置 FAILED
            if t.get("task_type") == "write_chapter":
                await db.col("chapters").update_one(
                    {"project_id": t.get("project_id"),
                     "chapter_number": (t.get("payload") or {}).get("chapter_number"),
                     "status": {"$nin": ["ARCHIVED", "PUBLISH_PENDING",
                                         "PUBLISHED", "QUARANTINED"]}},
                    {"$set": {"status": "FAILED", "publish_status": "blocked",
                              "updated_at": now()}})
            elif t.get("task_type") == "write_short_story":
                await short_story_mod.mark_story_failed(
                    db, t, "任务被用户取消")
        if not done:
            # 刚被 worker 领取：改走标志位，检查点生效
            await db.col("agent_tasks").update_one(
                {"_id": task_id, "status": {"$in": IN_PROGRESS}},
                {"$set": {"cancel_requested": True, "updated_at": now()}})
    else:
        res = await db.col("agent_tasks").update_one(
            {"_id": task_id, "status": {"$in": IN_PROGRESS}},
            {"$set": {"cancel_requested": True, "updated_at": now()}})
        if res.matched_count == 0:
            raise HTTPException(status_code=409, detail="任务状态已变化，无法取消")
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "取消请求已记录")
