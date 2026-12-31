"""小说项目：独立管理、策划、章节生产入口、项目概况。"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .. import config
from ..attribution import model_summary
from ..context import build_chapter_context
from ..db import Database, DuplicateKeyError
from ..deps import get_db, ok
from ..production import ARCHIVED_STATUSES, enqueue_task
from ..score_guard import score_guard_overview
from ..utils import cost_match, new_id, now, page_args, paged, serialize
from ..volumes import chapter_volume_fields, default_volumes, enrich_project, project_volumes, sync_volumes_from_plan, validate_volumes

router = APIRouter(prefix="/projects", tags=["projects"])

ACTIVE_TASK_STATES = ["PENDING", "RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED", "PUBLISH_PENDING"]


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    genre: str = ""
    description: str = ""
    target_audience: str = ""
    style_guide: str = ""
    total_outline: str = ""
    target_chapters: int = 200
    cost_limit: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    model_overrides: dict = {}
    # 自动续写：默认关；开启时本轮最多自动排 auto_continue_max_chapters 章（1-1000）
    auto_continue: bool = False
    auto_continue_max_chapters: int = Field(default=10, ge=1, le=1000)


class ProjectUpdate(BaseModel):
    name: str | None = None
    genre: str | None = None
    description: str | None = None
    target_audience: str | None = None
    style_guide: str | None = None
    total_outline: str | None = None
    core_positioning: str | None = None
    core_conflict: str | None = None
    opening_hook: str | None = None
    target_chapters: int | None = None
    cost_limit: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    model_overrides: dict | None = None
    status: str | None = None
    auto_continue: bool | None = None
    auto_continue_max_chapters: int | None = Field(default=None, ge=1, le=1000)


class VolumesIn(BaseModel):
    volumes: list[dict] = []


class ProduceRequest(BaseModel):
    chapter_number: int | None = Field(default=None, ge=1)
    count: int = 1
    priority: int = 5


async def _validate_model_overrides(db: Database, overrides) -> dict:
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise HTTPException(status_code=400, detail="项目模型覆盖必须是对象")
    clean = {}
    for k, v in overrides.items():
        if k not in config.MODEL_TASK_TYPES:
            raise HTTPException(status_code=400, detail=f"未知任务类型：{k}")
        if v in (None, ""):
            continue
        if not isinstance(v, str):
            raise HTTPException(status_code=400, detail=f"模型覆盖 {k} 必须是模型 ID 字符串")
        if not await db.col("model_configs").find_one({"_id": v}):
            raise HTTPException(status_code=400, detail=f"模型不存在：{v}")
        clean[k] = v
    return clean


@router.get("")
async def list_projects(page: int = 1, page_size: int = 12, search: str = "", status: str = "", genre: str = "",
                        db: Database = Depends(get_db)):
    q: dict = {}
    if search:
        q["$or"] = [{"name": {"$regex": re.escape(search), "$options": "i"}}, {"description": {"$regex": re.escape(search), "$options": "i"}}]
    if status:
        q["status"] = status
    if genre:
        q["genre"] = genre
    total = await db.col("projects").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for p in db.col("projects").find(q).sort("updated_at", -1).skip(skip).limit(limit):
        ch_count = await db.col("chapters").count_documents({"project_id": p["_id"]})
        archived = await db.col("chapters").count_documents({"project_id": p["_id"], "status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}})
        active_tasks = await db.col("agent_tasks").count_documents({"project_id": p["_id"], "status": {"$in": ACTIVE_TASK_STATES}})
        cost_agg = await db.col("model_usage").aggregate([
            {"$match": cost_match({"project_id": p["_id"]})}, {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
        item = enrich_project(serialize(p))
        item["stats"] = {"chapters": ch_count, "archived_chapters": archived, "active_tasks": active_tasks,
                         "cost": round(cost_agg[0]["cost"], 6) if cost_agg else 0.0}
        items.append(item)
    return ok(paged(items, total, page, page_size))


@router.post("")
async def create_project(payload: ProjectCreate, db: Database = Depends(get_db)):
    if await db.col("projects").find_one({"name": payload.name}):
        raise HTTPException(status_code=409, detail="已存在同名小说项目")
    data = payload.model_dump()
    data["model_overrides"] = await _validate_model_overrides(db, data.get("model_overrides"))
    doc = {"_id": new_id("proj_"), **data, "status": "draft",
           "volumes": default_volumes(), "volumes_manual": False,
           "auto_continue_count": 0, "auto_continue_stop_reason": None,
           "created_at": now(), "updated_at": now()}
    try:
        await db.col("projects").insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="已存在同名小说项目")
    await db.log("project", f"创建小说项目《{payload.name}》", project_id=doc["_id"])
    return ok(enrich_project(serialize(doc)), "项目已创建")


@router.get("/{project_id}")
async def get_project(project_id: str, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    return ok(enrich_project(serialize(p)))


@router.get("/{project_id}/volumes")
async def get_volumes(project_id: str, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    data = enrich_project(serialize(p))
    return ok({"volumes": data["volumes"], "volumes_manual": data["volumes_manual"]})


@router.put("/{project_id}/volumes")
async def update_volumes(project_id: str, payload: VolumesIn, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    try:
        volumes = validate_volumes(payload.volumes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    manual = bool(payload.volumes)
    res = await db.col("projects").update_one({"_id": project_id}, {"$set": {
        "volumes": volumes, "volumes_manual": manual,
        "volumes_source": "manual" if manual else "default", "updated_at": now()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="记录不存在")
    await db.log("project", f"更新分卷（{len(volumes)} 卷）", project_id=project_id)
    data = enrich_project(serialize(await db.col("projects").find_one({"_id": project_id})))
    return ok({"volumes": data["volumes"], "volumes_manual": data["volumes_manual"]},
              "分卷已保存")


@router.post("/{project_id}/volumes/sync-from-plan")
async def sync_volumes(project_id: str, db: Database = Depends(get_db)):
    try:
        result = await sync_volumes_from_plan(db, project_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    result = dict(result)
    result["volumes"] = enrich_project({"volumes": result["volumes"]})["volumes"]
    return ok(result, result.get("reason") or "分卷同步完成")


@router.put("/{project_id}")
async def update_project(project_id: str, payload: ProjectUpdate, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    updates = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "model_overrides" in updates:
        updates["model_overrides"] = await _validate_model_overrides(
            db, updates["model_overrides"])
    # 自动续写开关语义：关->开重置本轮计数与停止原因；开->关记录手动关闭
    if updates.get("auto_continue") is True and not p.get("auto_continue"):
        updates["auto_continue_count"] = 0
        updates["auto_continue_stop_reason"] = None
        # 清掉上一轮遗留的预留章号，避免新一轮首个章不计数（上限少 1 章）
        updates["auto_continue_reserved_for"] = None
        if not updates.get("auto_continue_max_chapters") and not p.get("auto_continue_max_chapters"):
            updates["auto_continue_max_chapters"] = 10
        # 开启即续排：若最近一章已完成（待发布/已归档/已发布），写 pending 标记，
        # worker 下一轮补触发 maybe_auto_continue 排下一章；否则用户开启后不会自动开始。
        latest_ch = await db.col("chapters").find_one(
            {"project_id": project_id}, {"chapter_number": 1, "status": 1},
            sort=[("chapter_number", -1)])
        if latest_ch and latest_ch.get("status") in ARCHIVED_STATUSES:
            updates["auto_continue_pending"] = {
                "chapter_number": int(latest_ch["chapter_number"]),
                "parent_task_id": None, "marked_at": now()}
        # 只清残留旧锁；用户暂停/取消是明确意图，开启自动续写绝不擅自恢复
        paused_res = await db.col("agent_tasks").update_many(
            {"project_id": project_id, "task_type": "write_chapter",
             "status": "PENDING",
             "$or": [{"locked_by": {"$ne": None}},
                      {"execution_token": {"$ne": None}},
                      {"lease_expires_at": {"$ne": None}}]},
            {"$set": {"locked_by": None, "execution_token": None,
                      "lease_expires_at": None, "updated_at": now()}})
        if paused_res.modified_count:
            await db.log("auto_continue",
                         f"开启自动续写：已清 {paused_res.modified_count} 个待写任务的残留锁（用户暂停/取消未动）",
                         project_id=project_id)
    elif updates.get("auto_continue") is False and p.get("auto_continue"):
        updates["auto_continue_stop_reason"] = "已手动关闭自动续写"
    if "name" in updates and updates["name"] != p["name"]:
        if await db.col("projects").find_one({"name": updates["name"], "_id": {"$ne": project_id}}):
            raise HTTPException(status_code=409, detail="已存在同名小说项目")
    if updates:
        updates["updated_at"] = now()
        try:
            res = await db.col("projects").update_one(
                {"_id": project_id, "status": {"$ne": "deleting"}},
                {"$set": updates})
        except DuplicateKeyError:
            raise HTTPException(status_code=409, detail="已存在同名小说项目")
        if res.matched_count == 0:
            raise HTTPException(status_code=404, detail="记录不存在")
    return ok(enrich_project(serialize(await db.col("projects").find_one({"_id": project_id}))), "项目已更新")


@router.delete("/{project_id}")
async def delete_project(project_id: str, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 先原子标记 deleting 关门：此后入队/更新被拒，再做存在性检查，
    # 防检查与级联之间新任务/新章节溜进来被误删或留孤儿。
    claim = new_id("del_")
    marked = await db.col("projects").find_one_and_update(
        {"_id": project_id, "status": {"$ne": "deleting"}},
        {"$set": {"status": "deleting", "delete_claim": claim,
                  "updated_at": now()}})
    if marked is None:
        raise HTTPException(status_code=409, detail="项目正在删除")
    async def _abort(detail: str):
        await db.col("projects").update_one(
            {"_id": project_id, "delete_claim": claim},
            {"$set": {"status": p.get("status") or "draft",
                      "updated_at": now()},
             "$unset": {"delete_claim": ""}})
        raise HTTPException(status_code=409, detail=detail)
    if await db.col("chapters").count_documents({"project_id": project_id}) > 0:
        await _abort("项目已有章节，禁止删除；请将状态改为“已归档”")
    if await db.col("agent_tasks").count_documents(
            {"project_id": project_id,
             "status": {"$in": ACTIVE_TASK_STATES}}) > 0:
        await _abort("项目存在进行中的任务，不能删除")
    # 级联删除项目全部关联数据，不留孤儿（有章节/活跃任务已在上面拒绝）
    cascade = ["story_bibles", "characters", "character_relations", "plot_arcs",
               "chapter_plans", "chapters", "chapter_versions", "story_memories",
               "foreshadows", "story_events", "agent_tasks", "agent_runs",
               "reviews", "originality_checks", "compliance_checks",
               "publishing_jobs", "publishing_records", "performance_metrics",
               "topic_candidates", "chapter_splits", "task_logs",
               "score_guard_events", "ops_reports"]
    removed: dict[str, int] = {}
    for col in cascade:
        res = await db.col(col).delete_many({"project_id": project_id})
        if res.deleted_count:
            removed[col] = res.deleted_count
    # 以 work_id 关联的真实数据快照一并清理
    res = await db.col("performance_snapshots").delete_many(
        {"work_id": project_id})
    if res.deleted_count:
        removed["performance_snapshots"] = res.deleted_count
    # 文件级联：发布包与归档目录（符号链接不跟随删除）
    import shutil as _shutil
    for _base in (config.PACKAGE_DIR, config.ARCHIVE_DIR, config.EXPORT_DIR):
        _dir = _base / project_id
        if _dir.is_dir() and not _dir.is_symlink():
            _shutil.rmtree(_dir, ignore_errors=True)
    await db.col("projects").delete_one(
        {"_id": project_id, "delete_claim": claim})
    await db.log("project", f"删除项目《{p.get('name')}》并级联清理关联数据",
                 level="WARNING", project_id=project_id, removed=removed)
    return ok({"removed": removed}, "项目已删除")


@router.get("/{project_id}/overview")
async def project_overview(project_id: str, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    ch_status: dict[str, int] = {}
    async for row in db.col("chapters").aggregate([{"$match": {"project_id": project_id}},
                                                    {"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        ch_status[row["_id"]] = row["n"]
    words_agg = await db.col("chapters").aggregate([
        {"$match": {"project_id": project_id, "status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}}},
        {"$group": {"_id": None, "words": {"$sum": "$word_count"}}}]).to_list(1)
    task_status: dict[str, int] = {}
    async for row in db.col("agent_tasks").aggregate([{"$match": {"project_id": project_id}},
                                                       {"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        task_status[row["_id"]] = row["n"]
    cost_agg = await db.col("model_usage").aggregate([
        {"$match": cost_match({"project_id": project_id})},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}, "tokens": {"$sum": "$total_tokens"}, "calls": {"$sum": 1}}}]).to_list(1)
    _vols = project_volumes(p)
    recent_chapters = []
    async for c in db.col("chapters").find(
            {"project_id": project_id}, {"content": 0}).sort("chapter_number", -1).limit(5):
        item = serialize(c)
        item.update(chapter_volume_fields(_vols, c.get("chapter_number")))
        recent_chapters.append(item)
    recent_tasks = [serialize(t) async for t in db.col("agent_tasks").find(
        {"project_id": project_id}, {"checkpoint": 0}).sort("created_at", -1).limit(6)]
    # 质量均分口径：只计 LLM 审查（排除 deterministic_only 的 0 分记录），
    # 分母与 review_count 一致
    quality = await db.col("reviews").aggregate([
        {"$match": {"project_id": project_id, "source": "llm+deterministic",
                    "total": {"$gt": 0}}},
        {"$group": {"_id": None, "avg": {"$avg": "$total"}, "count": {"$sum": 1}}}]).to_list(1)
    return ok({
        "model_composition": serialize(await model_summary(db, project_id=project_id)),
        "model_summary": serialize(await model_summary(db, project_id=project_id)),
        "project": enrich_project(serialize(p)),
        "chapter_status": ch_status,
        "chapter_count": sum(ch_status.values()),
        "total_words": (words_agg[0]["words"] if words_agg else 0),
        "task_status": task_status,
        "cost": {"cost": round(cost_agg[0]["cost"], 6) if cost_agg else 0.0,
                 "tokens": cost_agg[0]["tokens"] if cost_agg else 0, "calls": cost_agg[0]["calls"] if cost_agg else 0},
        "recent_chapters": recent_chapters,
        "recent_tasks": recent_tasks,
        "quality": {"avg_score": round(quality[0]["avg"], 1) if quality else None,
                    "review_count": quality[0]["count"] if quality else 0},
        "counts": {
            "characters": await db.col("characters").count_documents({"project_id": project_id}),
            "foreshadows_open": await db.col("foreshadows").count_documents({"project_id": project_id, "status": {"$ne": "resolved"}}),
            "memories": await db.col("story_memories").count_documents({"project_id": project_id}),
            "reviews": await db.col("reviews").count_documents({"project_id": project_id}),
            "pending_publish": await db.col("publishing_records").count_documents({"project_id": project_id, "status": "PUBLISH_PENDING"}),
            "quarantined": await db.col("chapters").count_documents({"project_id": project_id, "status": "QUARANTINED"}),
        },
    })


@router.get("/{project_id}/score-guard")
async def project_score_guard(project_id: str, db: Database = Depends(get_db)):
    """分数趋势守卫：近章总分/关键维度趋势、守卫状态、诊断与已应用策略。"""
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    return ok(await score_guard_overview(db, project_id))


@router.post("/{project_id}/auto-plan")
async def auto_plan(project_id: str, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    existing = await db.col("agent_tasks").find_one({
        "project_id": project_id, "task_type": "plan_novel", "idempotency_key": "plan_novel",
        "status": {"$in": ACTIVE_TASK_STATES}})
    if existing:
        return ok({"task": serialize(existing), "deduplicated": True}, "策划任务已在队列中")
    # 失败的策划任务重排：重置为 PENDING 从断点继续，不被幂等键永久挡住
    failed = await db.col("agent_tasks").find_one({
        "project_id": project_id, "task_type": "plan_novel",
        "idempotency_key": "plan_novel", "status": "FAILED"})
    if failed:
        ok_reset = await db.transition_task(
            failed, "PENDING", "策划失败后重新排队",
            extra_set={"attempts": 0, "error": None, "finished_at": None,
                       "locked_by": None, "execution_token": None,
                       "lease_expires_at": None, "cancel_requested": False,
                       "paused": False},
            expect={"status": "FAILED"})
        if ok_reset:
            task = await db.col("agent_tasks").find_one({"_id": failed["_id"]})
            return ok({"task": serialize(task), "deduplicated": False},
                      "策划任务已重新排队")
    task, _ = await enqueue_task(db, project_id, "plan_novel", {}, priority=8, idempotency_key="plan_novel")
    return ok({"task": serialize(task), "deduplicated": False}, "策划任务已创建")


@router.post("/{project_id}/produce")
async def produce(project_id: str, payload: ProduceRequest, db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    if payload.count < 1 or payload.count > 20:
        raise HTTPException(status_code=400, detail="生产数量应在 1-20 之间")
    numbers: list[int] = []
    if payload.chapter_number is not None:
        numbers = [int(payload.chapter_number)]
    else:
        last = await db.col("chapters").find_one({"project_id": project_id, "status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}},
                                                sort=[("chapter_number", -1)])
        start = int((last or {}).get("chapter_number", 0)) + 1
        planned_max = await db.col("chapter_plans").find_one({"project_id": project_id}, sort=[("chapter_number", -1)])
        start = min(start, int((planned_max or {}).get("chapter_number", start)))
        # 跳过已有进行中任务
        busy = {int(t["payload"].get("chapter_number", 0)) async for t in db.col("agent_tasks").find({
            "project_id": project_id, "task_type": "write_chapter", "status": {"$in": ACTIVE_TASK_STATES}})}
        n = start
        while len(numbers) < payload.count:
            if n not in busy:
                numbers.append(n)
            n += 1
    tasks, dedup = [], 0
    for n in numbers:
        if n < 1:
            raise HTTPException(status_code=400, detail="章节编号必须从 1 开始")
        key = f"write:{n}"
        existing = await db.col("agent_tasks").find_one({
            "project_id": project_id, "idempotency_key": key,
            "status": {"$in": ACTIVE_TASK_STATES + ["PUBLISHED"]}})
        if existing:
            tasks.append(serialize(existing))
            dedup += 1
            continue
        failed = await db.col("agent_tasks").find_one({"project_id": project_id, "idempotency_key": key, "status": "FAILED"})
        if failed:
            key = f"write:{n}:retry:{new_id()[:6]}"
        task, created = await enqueue_task(db, project_id, "write_chapter", {"chapter_number": n},
                                           priority=payload.priority, idempotency_key=key)
        tasks.append(serialize(task))
        if not created:
            dedup += 1
    return ok({"tasks": tasks, "deduplicated": dedup, "chapter_numbers": numbers}, "章节生产任务已提交")


@router.get("/{project_id}/context-preview")
async def context_preview(project_id: str, chapter_number: int = Query(1, ge=1), db: Database = Depends(get_db)):
    p = await db.col("projects").find_one({"_id": project_id})
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    ctx = await build_chapter_context(db, project_id, chapter_number)
    return ok(serialize(ctx))


@router.get("/{project_id}/export")
async def export_project_data(project_id: str, db: Database = Depends(get_db)):
    from ..export import export_project
    try:
        res = await export_project(db, project_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return ok(res, "导出完成")
