"""任务中心：任务列表、暂停、恢复、重试、取消、状态变更日志、手动调度的通用入口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..db import Database, TASK_STATES
from ..deps import get_db, ok
from ..production import enqueue_task
from ..utils import now, page_args, paged, serialize

router = APIRouter(prefix="/tasks", tags=["tasks"])
ACTIVE = ["PENDING", "RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED", "PUBLISH_PENDING"]
# 可暂停/取消的“进行中”状态：APPROVED/ARCHIVED/PUBLISH_PENDING 已由 worker 处理完毕，等待后续发布流程
IN_PROGRESS = ["PENDING", "RUNNING", "REVIEWING", "REVISING"]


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
        q["$or"] = [{"_id": {"$regex": search, "$options": "i"}}, {"error": {"$regex": search, "$options": "i"}}]
    total = await db.col("agent_tasks").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for t in db.col("agent_tasks").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = serialize(t)
        if t.get("project_id"):
            p = await db.col("projects").find_one({"_id": t["project_id"]}, {"name": 1})
            item["project_name"] = (p or {}).get("name", "")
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
    if payload.task_type not in ("write_chapter", "plan_novel", "publish_prepare"):
        raise HTTPException(status_code=400, detail="task_type 仅支持 write_chapter / plan_novel / publish_prepare")
    if payload.task_type in ("write_chapter", "plan_novel", "publish_prepare") and not payload.project_id:
        raise HTTPException(status_code=400, detail="该任务类型需要 project_id")
    if payload.project_id and not await db.col("projects").find_one({"_id": payload.project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    task, created = await enqueue_task(db, payload.project_id, payload.task_type, payload.payload,
                                       priority=payload.priority, idempotency_key=payload.idempotency_key)
    return ok({"task": serialize(task), "created": created}, "任务已创建" if created else "已存在相同幂等键任务")


@router.get("/{task_id}")
async def get_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    data = serialize(t)
    data["logs"] = [serialize(l) async for l in db.col("task_logs").find({"task_id": task_id}).sort("created_at", 1)]
    data["runs"] = [serialize(r) async for r in db.col("agent_runs").find({"task_id": task_id}).sort("created_at", 1)]
    data["llm_calls"] = [serialize(u) async for u in db.col("model_usage").find({"task_id": task_id}).sort("created_at", 1)]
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
        raise HTTPException(status_code=409, detail=f"当前状态 {t['status']} 不可暂停（仅进行中的任务可暂停）")
    if t.get("paused"):
        return ok(serialize(t), "任务已处于暂停状态")
    await db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {"paused": True, "updated_at": now()}})
    if t["status"] == "PENDING":
        await db.log("task", "任务已暂停（PENDING）", project_id=t.get("project_id"), task_id=task_id)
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
    updated = {"paused": False, "updated_at": now()}
    if t["status"] == "FAILED" and t.get("error") == "用户取消任务":
        updated.update({"status": "PENDING", "attempts": 0, "cancel_requested": False, "error": None, "finished_at": None})
    await db.col("agent_tasks").update_one({"_id": task_id}, {"$set": updated})
    if updated.get("status") == "PENDING":
        await db.col("task_logs").insert_one({"_id": "tlog_" + __import__("uuid").uuid4().hex, "task_id": task_id,
                                              "project_id": t.get("project_id"), "from_status": t["status"],
                                              "to_status": "PENDING", "reason": "恢复已取消任务", "created_at": now()})
    await db.log("task", "任务已恢复", project_id=t.get("project_id"), task_id=task_id)
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "任务已恢复，将从断点继续")


@router.post("/{task_id}/retry")
async def retry_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    if t["status"] == "QUARANTINED":
        raise HTTPException(status_code=409, detail="合规隔离的任务不能重试")
    if t["status"] in ACTIVE and not t.get("paused"):
        raise HTTPException(status_code=409, detail="任务仍在进行中，无需重试")
    await db.transition_task(t, "PENDING", "人工重试任务（保留检查点）", extra_set={
        "paused": False, "attempts": 0, "cancel_requested": False, "error": None,
        "locked_by": None, "lease_expires_at": None, "finished_at": None})
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "任务已重置为 PENDING，将从断点继续")


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, db: Database = Depends(get_db)):
    t = await db.col("agent_tasks").find_one({"_id": task_id})
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在")
    if t["status"] not in IN_PROGRESS and t["status"] != "PUBLISH_PENDING":
        raise HTTPException(status_code=409, detail=f"当前状态 {t['status']} 不可取消")
    if t["status"] == "PENDING":
        await db.transition_task(t, "FAILED", "用户取消任务", extra_set={"error": "用户取消任务", "cancel_requested": True})
    else:
        await db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {"cancel_requested": True, "updated_at": now()}})
    return ok(serialize(await db.col("agent_tasks").find_one({"_id": task_id})), "取消请求已记录")
