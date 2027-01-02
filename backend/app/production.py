"""章节生产引擎：状态机、断点检查点、自动返工（最多3轮）、记忆更新、归档与发布准备。"""
from __future__ import annotations

import asyncio
import hashlib
import math
import logging
from pathlib import Path

from . import checks, config
from .agents import (compliance_review_agent, memory_agent, originality_review_agent,
                     plot_agent, quality_review_agent, reviser_agent, scene_plan_agent, writer_agent)
from .context import build_chapter_context
from .db import Database, DuplicateKeyError, maintenance_write_blocked
from .llm import LLMError
from .score_guard import evaluate_score_guard, prepare_score_guard_for_chapter
from .checks import normalize_risk
from .utils import chapter_heading, count_cjk_words, iso, new_id, normalize_paragraphs, now, shingle_hashes, task_type_cn, write_text_lf
from .volumes import adjust_volumes_for_split, project_volumes

logger = logging.getLogger("novelfactory.production")

STAGE_PROGRESS = {"start": 0, "context": 5, "scene_plan": 15, "draft": 35, "review": 55, "revising": 60,
                  "memory": 80, "archive": 90, "publish_prep": 95, "done": 100, "quarantined": 100, "failed": 100,
                  # 短故事管线阶段（write_short_story）
                  "outline": 10, "generating": 35, "reviewing": 55}


class TaskPaused(Exception):
    pass


class TaskCancelled(Exception):
    pass


class LeaseLost(Exception):
    """租约已转移给其他 worker，旧执行体必须中止写入（fencing）。"""


async def cancel_split_children(db: Database, parent_task_id: str | None) -> int:
    """取消任务时级联取消其 auto-split 待排子任务（已执行的子任务不动）。"""
    if not parent_task_id:
        return 0
    children = [t async for t in db.col("agent_tasks").find({
        "parent_task_id": parent_task_id, "status": "PENDING",
        "idempotency_key": {"$regex": "^auto-split:"}})]
    cancelled = 0
    for child in children:
        ok = await db.transition_task(
            child, "FAILED", "父任务取消，级联取消拆章待排子任务",
            extra_set={"error": "父任务取消", "cancel_requested": True,
                       "locked_by": None, "execution_token": None,
                       "lease_expires_at": None, "finished_at": now()},
            expect={"status": "PENDING"})
        cancelled += 1 if ok else 0
    return cancelled


TASK_TYPES = ("write_chapter", "plan_novel", "publish_prepare", "write_short_story",
              "detemplate_polish")
ACTIVE_TASK_STATUSES = ["PENDING", "RUNNING", "REVIEWING", "REVISING",
                        "APPROVED", "ARCHIVED", "PUBLISH_PENDING"]


def validate_task_payload(task_type: str, payload) -> dict:
    """任务载荷校验：类型/章号/计划数/章节列表畸形一律拒绝入队。"""
    if task_type not in TASK_TYPES:
        raise ValueError(f"未知任务类型：{task_type}")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("任务载荷必须是对象")
    out = dict(payload)
    if task_type == "write_chapter":
        n = out.get("chapter_number")
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 100000:
            raise ValueError("write_chapter 载荷 chapter_number 必须是 1-100000 的整数")
    elif task_type == "plan_novel":
        pc = out.get("plan_chapters")
        if pc is not None and (isinstance(pc, bool) or not isinstance(pc, int)
                               or not 0 <= pc <= 1000):
            raise ValueError("plan_novel 载荷 plan_chapters 必须是 0-1000 的整数")
    elif task_type == "write_short_story":
        sid = out.get("story_id")
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError("write_short_story 载荷 story_id 必须是非空字符串")
        out["story_id"] = sid.strip()
    elif task_type == "publish_prepare":
        ids = out.get("chapter_ids")
        if ids is not None:
            if not isinstance(ids, list) or len(ids) > 1000 or \
                    any(not isinstance(x, str) or not x for x in ids):
                raise ValueError("publish_prepare 载荷 chapter_ids 必须是章节 ID 字符串列表")
            out["chapter_ids"] = list(dict.fromkeys(ids))
    elif task_type == "detemplate_polish":
        if out.get("scope", "all") not in ("all", "first3", "opening3",
                                           "first10", "unpublished"):
            raise ValueError("detemplate_polish 载荷 scope 不合法")
        mr = out.get("max_rounds", 2)
        if isinstance(mr, bool) or not isinstance(mr, int) or not 1 <= mr <= 3:
            raise ValueError("detemplate_polish 载荷 max_rounds 必须是 1-3 的整数")
        cap = out.get("cost_cap", 0)
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) \
                or not math.isfinite(float(cap)) or cap < 0:
            raise ValueError("detemplate_polish 载荷 cost_cap 必须是有限非负数")
    return out


async def enqueue_task(db: Database, project_id: str | None, task_type: str, payload: dict,
                       *, priority: int = 5, idempotency_key: str | None = None,
                       parent_task_id: str | None = None, agent: str = "orchestrator",
                       max_rework: int | None = None) -> tuple[dict, bool]:
    """创建任务；相同 project_id + idempotency_key 已存在时直接返回旧任务（幂等）。返回 (task, created)。"""
    payload = validate_task_payload(task_type, payload)
    if await maintenance_write_blocked(db):
        raise ValueError("系统恢复维护中，暂不接受新任务，请稍后再试")
    if project_id and task_type != "write_short_story":
        _proj = await db.col("projects").find_one(
            {"_id": project_id}, {"status": 1})
        if _proj and _proj.get("status") == "deleting":
            raise ValueError("项目正在删除，暂不接受新任务")
    if idempotency_key:
        existing = await db.col("agent_tasks").find_one({"project_id": project_id, "idempotency_key": idempotency_key})
        if existing:
            existing["_deduplicated"] = True
            return existing, False
    # 同章双任务防重复（通用校验，不依赖调用方幂等键）：已有活跃任务写同章
    # 时直接返回旧任务；拆章子任务（auto-split 键）同理复用活跃任务。
    if task_type == "write_chapter" and project_id:
        active = await db.col("agent_tasks").find_one({
            "project_id": project_id, "task_type": "write_chapter",
            "payload.chapter_number": payload["chapter_number"],
            "status": {"$in": ACTIVE_TASK_STATUSES}})
        if active:
            active["_deduplicated"] = True
            return active, False
    # 同一短故事防重复：project_id 用 story id 做并发隔离（不建长篇 project），
    # 已有活跃 write_short_story 任务时直接返回旧任务。
    if task_type == "write_short_story":
        story_id = payload["story_id"]
        # APPROVED 为短故事任务终态，不计入活跃（否则完成后无法重新生成）
        active = await db.col("agent_tasks").find_one({
            "task_type": "write_short_story",
            "payload.story_id": story_id,
            "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
        if active:
            active["_deduplicated"] = True
            return active, False
    # 同项目去模板化润色防重复：已有活跃任务直接复用（与部分唯一索引
    # uq_task_active_detemplate 配套，冲突回查见下方 DuplicateKeyError）。
    if task_type == "detemplate_polish" and project_id:
        active = await db.col("agent_tasks").find_one({
            "project_id": project_id, "task_type": "detemplate_polish",
            "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
        if active:
            active["_deduplicated"] = True
            return active, False
    settings = await db.get_settings()
    doc = {
        "_id": new_id("task_"), "project_id": project_id, "task_type": task_type, "status": "PENDING",
        "priority": int(priority), "payload": payload or {}, "checkpoint": {}, "progress": 0,
        "attempts": 0, "max_attempts": 3, "rework_count": 0,
        "max_rework": int(max_rework if max_rework is not None else settings.get("max_rework_rounds", 3)),
        "max_rework_explicit": max_rework is not None,
        "execution_token": None,
        "paused": False, "cancel_requested": False, "locked_by": None, "lease_expires_at": None,
        "error": None, "result": None, "cost": 0.0, "tokens": 0, "idempotency_key": idempotency_key,
        "parent_task_id": parent_task_id, "agent": agent, "created_at": now(), "updated_at": now(),
        "started_at": None, "finished_at": None, "resume_count": 0,
    }
    try:
        await db.col("agent_tasks").insert_one(doc)
    except DuplicateKeyError:
        # 并发冲突回查：幂等键或活跃唯一索引（同章/同策划/同短故事）
        # 命中时复用胜者任务，绝不把重复入队报成失败或再建一个。
        existing = None
        if idempotency_key:
            existing = await db.col("agent_tasks").find_one(
                {"project_id": project_id, "idempotency_key": idempotency_key})
        if not existing and task_type == "write_chapter" and project_id:
            existing = await db.col("agent_tasks").find_one({
                "project_id": project_id, "task_type": "write_chapter",
                "payload.chapter_number": payload["chapter_number"],
                "status": {"$in": ACTIVE_TASK_STATUSES}})
        if not existing and task_type == "plan_novel" and project_id:
            existing = await db.col("agent_tasks").find_one({
                "project_id": project_id, "task_type": "plan_novel",
                "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
        if not existing and task_type == "detemplate_polish" and project_id:
            existing = await db.col("agent_tasks").find_one({
                "project_id": project_id, "task_type": "detemplate_polish",
                "status": {"$in": ["PENDING", "RUNNING",
                                   "REVIEWING", "REVISING"]}})
        if not existing and task_type == "write_short_story":
            existing = await db.col("agent_tasks").find_one({
                "task_type": "write_short_story",
                "payload.story_id": payload["story_id"],
                "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
        if existing:
            existing["_deduplicated"] = True
            return existing, False
        raise
    try:
        await db.col("task_logs").insert_one({
            "_id": new_id("tlog_"), "task_id": doc["_id"], "project_id": project_id, "from_status": None,
            "to_status": "PENDING", "reason": f"创建任务：{task_type_cn(task_type)}", "created_at": now()})
    except Exception:
        logger.exception("write enqueue task_log failed (task created)")
    await db.log("task", f"创建任务：{task_type_cn(task_type)}", project_id=project_id, task_id=doc["_id"], status="PENDING")
    return doc, True


# ==================== 自动续写（可选、默认关、有界） ====================
async def stop_auto_continue(db: Database, project_id: str | None, reason: str) -> bool:
    """停止自动续写并留痕：关开关 + 记录停止原因 + 系统日志。未开启时不做任何事。"""
    if not project_id:
        return False
    res = await db.col("projects").update_one(
        {"_id": project_id, "auto_continue": True},
        {"$set": {"auto_continue": False, "auto_continue_stop_reason": reason,
                  "updated_at": now()}})
    if res.matched_count:
        await db.log("auto_continue", f"自动续写已停止：{reason}", level="WARNING",
                     project_id=project_id)
        return True
    return False


async def mark_auto_continue_pending(db: Database, project_id: str,
                                     chapter_number: int,
                                     parent_task_id: str | None = None) -> None:
    """章节完成时先落 pending 标记，worker 周期补触发，防 enqueue 失败静默断链。"""
    project = await db.col("projects").find_one(
        {"_id": project_id}, {"auto_continue": 1})
    if not project or not project.get("auto_continue"):
        return
    await db.col("projects").update_one(
        {"_id": project_id, "auto_continue": True},
        {"$set": {"auto_continue_pending": {
            "chapter_number": int(chapter_number),
            "parent_task_id": parent_task_id, "marked_at": now()},
            "updated_at": now()}})


async def process_auto_continue_pending(db: Database) -> int:
    """worker 周期补触发所有 pending 自动续写；单项失败留标记下轮再试。"""
    projects = [p async for p in db.col("projects").find(
        {"auto_continue_pending": {"$ne": None}},
        {"auto_continue_pending": 1}).limit(20)]
    done = 0
    for proj in projects:
        pending = proj.get("auto_continue_pending") or {}
        chapter_number = pending.get("chapter_number")
        if not chapter_number:
            await db.col("projects").update_one(
                {"_id": proj["_id"]}, {"$set": {"auto_continue_pending": None}})
            continue
        try:
            await maybe_auto_continue(db, proj["_id"], int(chapter_number),
                                      parent_task_id=pending.get("parent_task_id"))
            done += 1
        except Exception:
            logger.exception("auto-continue pending retry failed for %s", proj["_id"])
    return done


async def maybe_auto_continue(db: Database, project_id: str,
                              completed_chapter_number: int,
                              parent_task_id: str | None = None) -> dict | None:
    """maybe_auto_continue 入口：成功处理（排队/停止/已有任务）后清 pending 标记；
    抛异常时保留标记供 worker 补触发。只清本章的标记，不清更新的标记。"""
    try:
        result = await _maybe_auto_continue_inner(
            db, project_id, completed_chapter_number, parent_task_id)
    except Exception:
        raise
    await db.col("projects").update_one(
        {"_id": project_id,
         "auto_continue_pending.chapter_number": int(completed_chapter_number)},
        {"$set": {"auto_continue_pending": None, "updated_at": now()}})
    return result


async def _maybe_auto_continue_inner(db: Database, project_id: str,
                              completed_chapter_number: int,
                              parent_task_id: str | None = None) -> dict | None:
    """章节完成（PUBLISH_PENDING/ARCHIVED/PUBLISHED）后按项目配置排下一章。

    仅当项目 auto_continue 开启时生效（默认关）。有界保护，任一触发即停并留痕：
    本轮已自动排队章数达到 auto_continue_max_chapters、下一章超过 target_chapters、
    项目费用达到 cost_limit（>0 时，按成功+估算失败调用的已记录费用计）、
    上一章失败/隔离。用幂等键 auto-write:{n} + 活跃任务查重防重复排队；
    重复触发（断点重入/重复调用）不重复排、不重复计数。
    返回排队任务 dict；未排队返回 None。
    """
    project = await db.col("projects").find_one({"_id": project_id})
    if not project or not project.get("auto_continue"):
        return None
    # Qin 定版全程不人工：单章低分/critical/失败隔离不停止续写链，
    # 只有上限/目标章数/费用预算等硬边界才停。
    max_chapters = int(project.get("auto_continue_max_chapters") or 0)
    done_count = int(project.get("auto_continue_count") or 0)
    if "auto_continue_count" not in project:
        # 存量项目无计数器字段：补 0，否则原子预留的 $lt 条件匹配不到
        await db.col("projects").update_one(
            {"_id": project_id, "auto_continue_count": {"$exists": False}},
            {"$set": {"auto_continue_count": 0}})
    if max_chapters < 1 or done_count >= max_chapters:
        await stop_auto_continue(
            db, project_id,
            f"已达到本轮自动续写上限（{max_chapters} 章），自动续写停止")
        return None
    target = int(project.get("target_chapters") or 0)
    next_number = int(completed_chapter_number) + 1
    # 跳过已完成的章节（人工提前生产等情况），不为已完成章节计数
    while True:
        existing_ch = await db.col("chapters").find_one(
            {"project_id": project_id, "chapter_number": next_number}, {"status": 1})
        if existing_ch and existing_ch.get("status") in ARCHIVED_STATUSES:
            next_number += 1
            continue
        break
    # 下一章此前失败/隔离也不停链：照常排队重新生产（选优自动处置）。
    if target > 0 and next_number > target:
        await stop_auto_continue(
            db, project_id,
            f"下一章（第{next_number}章）已超过目标章数 {target}，自动续写停止")
        return None
    cost_limit = float(project.get("cost_limit") or 0)
    if cost_limit > 0:
        agg = await db.col("model_usage").aggregate([
            {"$match": {"project_id": project_id,
                        "$or": [{"success": True}, {"estimated": True}]}},
            {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
        spent = float(agg[0]["cost"]) if agg else 0.0
        if spent >= cost_limit:
            await stop_auto_continue(
                db, project_id,
                f"项目费用已达上限（已记录 {spent:.4f} / 上限 {cost_limit}），自动续写停止")
            return None
    # 已有活跃任务在写下一章（人工提交或上次自动排队）：不重复排、不计数
    active = await db.col("agent_tasks").find_one({
        "project_id": project_id, "task_type": "write_chapter",
        "payload.chapter_number": next_number,
        "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING",
                           "APPROVED", "ARCHIVED"]}})
    if active:
        # 用户暂停/取消是明确意图：自动续写绝不清 paused/cancel_requested
        # 把它偷偷恢复；只清残留旧锁（无暂停/取消时）。
        if active.get("paused") or active.get("cancel_requested"):
            await db.log("auto_continue",
                         f"下一章任务被用户暂停/取消，自动续写不擅自恢复（第{next_number}章）",
                         level="WARNING", project_id=project_id,
                         task_id=active["_id"])
            return active
        if active.get("status") == "PENDING" and (
                active.get("locked_by") or active.get("execution_token")
                or active.get("lease_expires_at")):
            await db.col("agent_tasks").update_one(
                {"_id": active["_id"], "status": "PENDING",
                 "paused": {"$ne": True}, "cancel_requested": {"$ne": True}},
                {"$set": {"locked_by": None, "execution_token": None,
                          "lease_expires_at": None, "updated_at": now()}})
            active = await db.col("agent_tasks").find_one({"_id": active["_id"]})
        return active
    # 原子预留一个名额（防并发触发超上限）；预留带章号标记，崩溃后重试
    # 同一章不重复计数（reserve 与 enqueue 之间崩溃可恢复）。
    # 预留带 owner token：退款只退自己预留的名额，防并发/重入误退他人预留
    reserve_token = project.get("auto_continue_reserve_token")
    already_reserved = project.get("auto_continue_reserved_for") == next_number
    if not already_reserved:
        reserve_token = new_id("acres_")
        reserved = await db.col("projects").update_one(
            {"_id": project_id, "auto_continue": True,
             "auto_continue_count": {"$lt": max_chapters},
             "auto_continue_reserved_for": {"$ne": next_number}},
            {"$inc": {"auto_continue_count": 1},
             "$set": {"auto_continue_reserved_for": next_number,
                      "auto_continue_reserve_token": reserve_token,
                      "updated_at": now()}})
        if not reserved.matched_count:
            fresh = await db.col("projects").find_one(
                {"_id": project_id},
                {"auto_continue_reserved_for": 1, "auto_continue_reserve_token": 1})
            if (fresh or {}).get("auto_continue_reserved_for") == next_number:
                already_reserved = True
                reserve_token = (fresh or {}).get("auto_continue_reserve_token")
            else:
                await stop_auto_continue(
                    db, project_id,
                    f"已达到本轮自动续写上限（{max_chapters} 章），自动续写停止")
                return None
    async def _refund():
        # owner token 匹配才退款；存量无 token 预留按章号退（兼容）
        guard: dict = {"_id": project_id, "auto_continue_reserved_for": next_number}
        if reserve_token:
            guard["auto_continue_reserve_token"] = reserve_token
        await db.col("projects").update_one(
            guard,
            {"$inc": {"auto_continue_count": -1},
             "$set": {"auto_continue_reserved_for": None,
                      "auto_continue_reserve_token": None, "updated_at": now()}})
    try:
        task, created = await enqueue_task(
            db, project_id, "write_chapter", {"chapter_number": next_number},
            priority=5, idempotency_key=f"auto-write:{next_number}",
            parent_task_id=parent_task_id)
    except Exception:
        await _refund()
        raise
    if not created:
        # 幂等键命中旧任务：活跃/已完成退名额不重复排；失败/隔离停链留痕，
        # 不把死任务当成功静默返回。
        await _refund()
        if task.get("status") in ("FAILED", "QUARANTINED"):
            # 旧任务已死：换幂等键重新排队，不停链等人工
            task2, _created2 = await enqueue_task(
                db, project_id, "write_chapter", {"chapter_number": next_number},
                priority=5,
                idempotency_key=f"auto-write:{next_number}:retry:{task['_id']}",
                parent_task_id=parent_task_id)
            return task2
        return task
    await db.log("auto_continue",
                 f"自动续写已排队第{next_number}章（本轮第 {done_count + 1}/{max_chapters} 章）",
                 project_id=project_id, task_id=task["_id"])
    return task


async def _save_checkpoint(db: Database, task_id: str, checkpoint: dict,
                           locked_by: str | None = None,
                           execution_token: str | None = None, **fields) -> None:
    update = {"checkpoint": checkpoint, "updated_at": now(),
              "progress": STAGE_PROGRESS.get(checkpoint.get("stage", ""), 0)}
    update.update(fields)
    query: dict = {"_id": task_id}
    if locked_by:
        query["locked_by"] = locked_by  # fencing：租约转移后旧执行体写不进去
    if execution_token:
        # 每次 claim 唯一令牌：同一 worker 重领/重试也与旧执行体区分
        query["execution_token"] = execution_token
    res = await db.col("agent_tasks").update_one(query, {"$set": update})
    if (locked_by or execution_token) and res.matched_count == 0:
        raise LeaseLost("任务租约已转移，旧执行体中止")


async def _refresh_task(db: Database, task_id: str) -> dict:
    return await db.col("agent_tasks").find_one({"_id": task_id})


async def _pause_if_requested(db: Database, task_id: str,
                              locked_by: str | None = None,
                              execution_token: str | None = None) -> bool:
    fresh = await _refresh_task(db, task_id)
    if locked_by and fresh.get("locked_by") not in (None, locked_by):
        raise LeaseLost("任务租约已转移，旧执行体中止")
    if execution_token and fresh.get("execution_token") != execution_token:
        raise LeaseLost("任务租约已转移，旧执行体中止")
    if fresh.get("cancel_requested"):
        raise TaskCancelled("用户取消任务")
    if fresh.get("paused"):
        raise TaskPaused("用户暂停任务")
    return True


async def _ensure_chapter_plan(db: Database, project: dict, chapter_number: int, task_id: str) -> dict:
    plan = await db.col("chapter_plans").find_one({"project_id": project["_id"], "chapter_number": chapter_number})
    if plan:
        return plan
    bible = await db.col("story_bibles").find_one({"project_id": project["_id"]}) or {}
    chars = [c async for c in db.col("characters").find({"project_id": project["_id"]})]
    arcs = [a async for a in db.col("plot_arcs").find({"project_id": project["_id"]})]
    existing = [p async for p in db.col("chapter_plans").find({"project_id": project["_id"]}).sort("chapter_number", 1)]
    main_plan = {"total_outline": project.get("total_outline", ""), "main_arc": next(
        ({"title": a.get("title"), "description": a.get("description")} for a in arcs if a.get("arc_type") == "main"), {}),
        "sub_arcs": [{"title": a.get("title"), "description": a.get("description"), "chapters": a.get("chapters", "")}
                     for a in arcs if a.get("arc_type") == "sub"]}
    pp = await plot_agent(db, project, main_plan, bible, chars, arcs, existing, start_chapter=chapter_number,
                          count=1, task_id=task_id)
    plans = pp.get("plans") or []
    p = plans[0] if plans else {}
    doc = {"_id": new_id("plan_"), "project_id": project["_id"], "chapter_number": chapter_number,
           "title": p.get("title", f"第{chapter_number}章"), "goal": p.get("goal", ""), "summary": p.get("summary", ""),
           "scenes": p.get("scenes", []), "key_events": p.get("key_events", []),
           "character_focus": p.get("character_focus", []), "foreshadow_actions": p.get("foreshadow_actions", []),
           "ending_hook": p.get("ending_hook", ""), "status": "planned", "created_at": now(), "updated_at": now()}
    try:
        await db.col("chapter_plans").insert_one(doc)
        return doc
    except DuplicateKeyError:
        # 并发已建计划（含已 done），不覆盖
        return await db.col("chapter_plans").find_one(
            {"project_id": project["_id"], "chapter_number": chapter_number})


def _archive_markdown(db_archive_dir: Path, project: dict, chapter_number: int, version_number: int,
                      title: str, content: str) -> str:
    """写归档 Markdown；文件名带版本号，已存在则不覆盖。"""
    d = db_archive_dir / project["_id"]
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"chapter_{chapter_number:04d}_v{version_number}.md"
    content = normalize_paragraphs(content)
    if path.exists() and content in path.read_text(encoding="utf-8", errors="ignore"):
        return str(path)
    # 不存在或半成品（崩溃截断）：临时文件 + 原子 rename
    text = f"# {chapter_heading(chapter_number, title)}\n\n> 作品：{project.get('name')} | 版本：v{version_number} | 归档时间：{iso(now())}\n\n{content}\n"
    tmp = path.with_suffix(f".md.tmp{new_id()[:6]}")
    write_text_lf(tmp, text, exclusive=True)
    tmp.replace(path)
    return str(path)


def _det_id(prefix: str, *parts) -> str:
    """确定性 ID：断点重入时同一逻辑记录生成同一 _id，天然幂等。"""
    raw = "|".join(str(x) for x in parts)
    return prefix + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:32]


async def _add_version(db: Database, chapter_id: str, project_id: str, chapter_number: int, version_number: int,
                       title: str, content: str, source: str, task_id: str | None,
                       extra: dict | None = None,
                       fencing: dict | None = None) -> dict:
    """落章节版本（幂等）：同 chapter+version 已存在则复用已落版本。

    覆盖「版本已落库、checkpoint 未保存就崩溃」的重跑场景，不撞唯一索引，
    调用方应以返回文档的 title/content 为准。
    """
    if fencing and task_id:
        # fencing：落版本前校验任务租约仍归本执行体，旧执行体不得写新版本
        guard: dict = {"_id": task_id}
        if fencing.get("locked_by"):
            guard["locked_by"] = fencing["locked_by"]
        if fencing.get("execution_token"):
            guard["execution_token"] = fencing["execution_token"]
        if len(guard) > 1 and not await db.col("agent_tasks").find_one(guard, {"_id": 1}):
            raise LeaseLost("任务租约已转移，旧执行体中止落版本")
    existing = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "version_number": version_number})
    if existing:
        return existing
    # 章节标题全书唯一性（生成/返工/校对落版本统一拦截）：与他章重复
    # 自动按内容重拟并留痕，防番茄「本书中存在重复标题」发布被拒。
    _others = [c async for c in db.col("chapters").find(
        {"project_id": project_id, "_id": {"$ne": chapter_id}},
        {"title": 1, "chapter_number": 1})]
    if title and any(checks.normalize_chapter_title(c.get("title") or "") ==
                     checks.normalize_chapter_title(title) for c in _others):
        _new_title = checks.suggest_unique_title(
            {"title": title, "chapter_number": chapter_number,
             "summary": (extra or {}).get("summary") or content[:80]},
            [c.get("title") or "" for c in _others])
        extra = {**(extra or {}), "title_renamed_from": title,
                 "title_rename_reason": "与全书其他章节标题重复，自动改名"}
        title = _new_title
    doc = {"_id": _det_id("ver_", chapter_id, version_number), "chapter_id": chapter_id,
           "project_id": project_id,
           "chapter_number": chapter_number, "version_number": version_number, "title": title,
           "content": content, "word_count": count_cjk_words(content), "source": source,
           "task_id": task_id, "created_at": now(), "created_by": "writer_agent"}
    if extra:
        doc.update(extra)
    try:
        await db.col("chapter_versions").insert_one(doc)
    except Exception:
        existing = await db.col("chapter_versions").find_one(
            {"chapter_id": chapter_id, "version_number": version_number})
        if existing:
            return existing
        raise
    return doc


ARCHIVED_STATUSES = ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]

# 自动续写上限的硬上限（防误填天文数字导致无上限真实模型费用）
AUTO_CONTINUE_MAX_LIMIT = 1000


DIMENSION_FLOORS = {"plot_advance": 65, "coherence": 65}
# 低分达标自动润色：质量分达到通过线但低于 88（三路全过、无硬伤）时，
# 不提高通过线，而是额外润色一轮再择优；润色不占用返工轮次，最多 1 次。
# 润色稿必须三路全过且质量分严格高于原稿才替换，否则保留原稿。
QUALITY_POLISH_BELOW = 88.0
# Qin 2026-12-30 定版：高分（>=quality_pass_score）无 critical 时，
# 普通 LLM major/minor 数量一律不阻断通过（降 minor 留痕），只有确定性
# major/critical 与单维度下限护栏阻断。此前第二阶段「有证据 major>=2
# 不过、minor>=12 不过」封顶已取消——第8章 89.3 分卡 2 条铺垫类
# major 停在返工上限即由此封顶造成。
# 例外（同日续定）：时间线/连续性 major 是硬伤，高分也不降级，
# 返工轮次内触发返工；耗尽后按全程自动选优归档待发布留痕。


def _evidenced(issue: dict) -> bool:
    # evidence_verified=False 为已验真失败；未标注（确定性/单测直调）视为有证据
    return issue.get("evidence_verified") is not False


def evaluate_quality(*, scores: dict, total: float, pass_score: float,
                     issues: list[dict], det_issues: list[dict],
                     dimension_floor: float = 50) -> dict:
    """质量通过判定。

    通过 = 总分 >= pass_score 且无硬性问题。硬性问题包括：
    - 确定性检查的 critical/major（字数超容忍带、首句残缺、段长、
      局部抄袭等硬规则）；
    - 有证据的 critical（evidence 验真失败的 critical 只留痕不误杀）；
    - 有证据的连续性 major（时间线/人物状态/剧情重复/世界观矛盾）；
    - 单维度下限：情节推进/前后连贯 >=65，其余 >= dimension_floor（默认 50）。
    普通 LLM major/minor 无论多少条都不阻断达标章节（Qin 定版）：
    达标通过时由调用方降为 minor 留痕；未达标时随分数一起触发返工。
    """
    det_hard = any(i.get("severity") in ("critical", "major") for i in det_issues)
    critical = any(i.get("severity") == "critical" and _evidenced(i) for i in issues)
    continuity_majors = [i for i in issues
                         if i.get("severity") == "major" and _evidenced(i)
                         and i not in det_issues and checks.is_continuity_issue(i)]
    continuity_fail = bool(continuity_majors)
    evidenced_majors = sum(1 for i in issues
                           if i.get("severity") == "major" and _evidenced(i)
                           and i not in det_issues)
    minor_count = sum(1 for i in issues if i.get("severity") == "minor"
                      and not checks.is_typo_issue(i)
                      and i.get("category") != "reader_experience")
    low_dimensions = []
    for key, value in (scores or {}).items():
        floor = max(float(dimension_floor), DIMENSION_FLOORS.get(key, 0))
        try:
            v = float(value)
        except (TypeError, ValueError):
            low_dimensions.append({"dimension": key, "score": None, "floor": floor})
            continue
        if isinstance(value, bool) or not math.isfinite(v):
            low_dimensions.append({"dimension": key, "score": None, "floor": floor})
        elif v < floor:
            low_dimensions.append({"dimension": key, "score": v, "floor": floor})
    if not isinstance(total, (int, float)) or isinstance(total, bool) \
            or not math.isfinite(float(total)):
        total = 0.0
    dimension_fail = bool(low_dimensions)
    hard_fail = det_hard or critical or continuity_fail or dimension_fail
    return {"passed": bool(total >= pass_score and not hard_fail),
            "hard_rule_failed": hard_fail, "det_hard": det_hard,
            "critical": critical, "continuity_fail": continuity_fail,
            "continuity_major_count": len(continuity_majors),
            "dimension_fail": dimension_fail,
            "low_dimensions": low_dimensions, "dimension_floor": float(dimension_floor),
            "evidenced_major_count": evidenced_majors,
            "minor_count": minor_count}


def evaluate_originality(*, risk_level: str, issues: list[dict],
                         internal_max_score: float, cross_max_score: float,
                         internal_threshold: float = 0.55,
                         cross_threshold: float = 0.55) -> dict:
    """原创性通过判定：仅高风险 / critical / 系统确定性重复·相似硬性阻断；
    LLM 普通 major 保留报告但不无限阻断。相似度超阈值本身也阻断。"""
    # 只有 major/critical 的重复·相似才阻断；LLM 常把普通提醒标成
    # 「跨项目相似/项目内重复」的 minor 建议（如"常见网文桥段"），
    # 不能当作确定性硬伤，否则风险=低、相似度≈0 的章节会被误判并无限返工。
    det_hard = any(i.get("type") in ("项目内重复", "项目内章节相似", "跨项目相似",
                                     "项目内局部相似", "跨项目局部相似",
                                     "短故事库重复", "短故事相似", "短故事局部相似",
                                     "与长篇章节相似", "与长篇章节局部相似")
                   and i.get("severity") in ("critical", "major")
                   for i in issues)
    critical = any(i.get("severity") == "critical" and _evidenced(i) for i in issues)
    evidenced_majors = sum(1 for i in issues
                           if i.get("severity") == "major" and _evidenced(i))
    # LLM major 数量不阻断（与质量判定同一口径）：确定性重复/相似已由
    # det_hard 覆盖，普通 LLM major 只留痕。
    hard = normalize_risk(risk_level) == "高" or det_hard or critical
    passed = (internal_max_score < internal_threshold
              and cross_max_score < cross_threshold and not hard)
    return {"passed": bool(passed), "hard": hard, "det_hard": det_hard,
            "critical": critical, "evidenced_major_count": evidenced_majors}


def select_best_candidate(candidates: list[dict],
                          guard_aware: bool = False) -> dict | None:
    """返工上限自动选优排序：critical 数最少、连续性 major 最少优先，
    其次多指标选优分（selection_score，短故事合成开篇/冲突/反转/结局/
    注水；长篇无此字段时回退质量总分），再其次质量分、版本最新。
    Qin 定版：低分/critical 也不停人工（短故事另有投稿质量淘汰线）。
    guard_aware（分数趋势守卫激活）：选优分兼顾阅读吸引力/情节推进，
    防返工为过审把吸引力越改越差。"""
    if not candidates:
        return None

    def _num(v, default=0.0):
        # NaN/Inf/脏类型一律按最低分处理，绝不让 NaN 排序把烂稿选成最优
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return default
        f = float(v)
        return f if math.isfinite(f) else default

    def _sel(c):
        v = c.get("selection_score")
        if isinstance(v, (int, float)) and not isinstance(v, bool) \
                and math.isfinite(float(v)):
            return float(v)
        total = _num(c.get("total"))
        if guard_aware:
            scores = c.get("scores") or {}
            def _dim(k):
                x = scores.get(k)
                return _num(x, total) if isinstance(x, (int, float)) \
                    and not isinstance(x, bool) else total
            return total + 0.3 * _dim("readability") + 0.2 * _dim("plot_advance")
        return total

    return sorted(candidates, key=lambda c: (
        # 合规是平台红线：合规通过稿永远优先于未通过稿（与质量分分开）
        0 if c.get("compliance_passed", True) else 1,
        int(_num(c.get("critical_count"), 999)),
        int(_num(c.get("continuity_major_count"), 999)),
        -_sel(c),
        -_num(c.get("total")),
        -int(_num(c.get("version_number")))))[0]


def downgrade_passed_majors(issues: list[dict], det_issues: list[dict]) -> list[dict]:
    """达标通过时把普通 LLM major 降为 minor 留痕（Qin 定版收敛口径）。

    保留 original_severity 与 downgraded 标记，审查文档/前端据此显示
    「已降级建议」而非失败；确定性问题与连续性 major 不降级。
    返回新列表不改原对象。
    """
    out = []
    for i in issues or []:
        if i.get("severity") == "major" and i not in (det_issues or []) \
                and not checks.is_continuity_issue(i):
            out.append({**i, "severity": "minor", "original_severity": "major",
                        "downgraded": True,
                        "downgrade_reason": "总分达标且无 critical，major 降为建议留痕"})
        else:
            out.append(i)
    return out


async def apply_typo_correction(db: Database, *, chapter_id: str, project_id: str,
                                chapter_number: int, version_number: int, title: str,
                                text: str, issues: list[dict], task_id: str | None,
                                settings: dict, det_issues: list[dict],
                                protected_terms=None,
                                model_attribution: dict | None = None) -> dict:
    """质量达标后的轻量校对修正：错别字不整章返工、不重跑三路审查。

    能唯一定位的 typo 自动替换并落新版本（source=typo_correction，记录
    改了哪几处）；定位不了/不唯一/解析失败的留痕提示人工，不编造替换。
    修正后只跑确定性检查：若引入新的确定性硬伤则整批放弃自动修正。
    返回 {applied, unresolved, version_number, version_id, content}；
    无可修正项时版本不变。
    """
    typo_issues = [i for i in issues or [] if checks.is_typo_issue(i)]
    if not typo_issues:
        return {"applied": [], "unresolved": [], "version_number": version_number,
                "version_id": None, "content": text}
    new_text, applied, skipped = checks.apply_typo_fixes(
        text, typo_issues, protected_terms=protected_terms)
    if not applied:
        return {"applied": [], "unresolved": skipped, "version_number": version_number,
                "version_id": None, "content": text}
    # 确定性复检：修正不得引入新的确定性硬伤（major/critical）
    heur = checks.quality_heuristics(
        new_text, word_count_min=int(settings.get("word_count_min", 2000)),
        word_count_max=int(settings.get("word_count_max", 6000) or 0),
        word_count_tolerance_ratio=float(settings.get("word_count_tolerance_ratio") or 1.15),
        protected_terms=protected_terms, title=title)
    old_hard = {(i.get("type"), str(i.get("evidence"))[:60]) for i in det_issues
                if i.get("severity") in ("critical", "major")}
    new_hard = [i for i in heur["issues"] if i.get("severity") in ("critical", "major")
                and (i.get("type"), str(i.get("evidence"))[:60]) not in old_hard]
    # 合规初筛复检：修正引入新的初筛命中则整批放弃
    old_hits = {(h.get("category"), str(h.get("evidence"))[:60])
                for h in checks.compliance_prefilter(text)}
    new_hits = [h for h in checks.compliance_prefilter(new_text)
                if (h.get("category"), str(h.get("evidence"))[:60]) not in old_hits]
    if new_hits:
        return {"applied": [], "version_number": version_number, "version_id": None,
                "content": text,
                "unresolved": skipped + [{"original": a["original"], "replacement": a["replacement"],
                                          "reason": "自动修正会引入新的合规初筛命中，未自动修正，需人工校对"}
                                         for a in applied]}
    if new_hard:
        return {"applied": [], "version_number": version_number, "version_id": None,
                "content": text,
                "unresolved": skipped + [{"original": a["original"], "replacement": a["replacement"],
                                          "reason": "自动修正会引入新的确定性问题，未自动修正，需人工校对"}
                                         for a in applied]}
    # 下一版本号被其他版本占用时顺延到最新版本之后，不冒充、不放弃
    latest = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id}, sort=[("version_number", -1)])
    new_ver_no = version_number + 1
    if latest and int(latest.get("version_number") or 0) >= new_ver_no \
            and latest.get("content") != new_text:
        new_ver_no = int(latest["version_number"]) + 1
    ver = await _add_version(
        db, chapter_id, project_id, chapter_number, new_ver_no, title, new_text,
        "typo_correction", task_id,
        extra={"typo_corrections": applied, "typo_unresolved": skipped,
               "source_version": version_number,
               "model_attribution": model_attribution,
               "proofread_by": "质量审查模型提出错别字、系统确定性替换"})
    # 幂等重入：同版本号已有版本但内容不一致（非本修正产生）时不冒充
    if ver.get("content") != new_text:
        return {"applied": [], "version_number": version_number, "version_id": None,
                "content": text,
                "unresolved": skipped + [{"reason": "下一版本号已被其他版本占用，未自动修正，需人工校对"}]}
    await db.col("chapters").update_one(
        {"_id": chapter_id, "status": {"$nin": ARCHIVED_STATUSES}},
        {"$set": {"title": title, "content": new_text,
                  "word_count": count_cjk_words(new_text),
                  "current_version_id": ver["_id"], "version_count": new_ver_no,
                  "updated_at": now()}})
    # 合规记录版本链同步推进：校对修正不改变合规结论，标注 typo_correction 链，
    # 发布检查据此接受当前版本（不再因版本+1 必失败）
    await db.col("compliance_checks").update_many(
        {"chapter_id": chapter_id, "version_number": version_number, "passed": True},
        {"$set": {"version_number": new_ver_no, "updated_at": now()},
         "$push": {"typo_correction_chain": {
             "from_version": version_number, "to_version": new_ver_no,
             "corrections": applied, "at": now()}}})
    await db.log("校对修正",
                 f"第{chapter_number}章质量达标后自动校对修正 {len(applied)} 处错别字"
                 f"（v{version_number}→v{new_ver_no}），未整章返工",
                 project_id=project_id, typo_corrections=applied)
    return {"applied": applied, "unresolved": skipped, "version_number": new_ver_no,
            "version_id": ver["_id"], "content": new_text}


async def _backfill_shingle_hashes(db: Database) -> int:
    """存量已归档章节懒回填 shingle_hashes：逐章流式处理，内存 O(单章)。"""
    count = 0
    missing = {"$or": [{"shingle_hashes": {"$exists": False}},
                       {"shingle_hashes": []}, {"shingle_hashes": None}]}
    cursor = db.col("chapters").find(
        {"status": {"$in": ARCHIVED_STATUSES}, "shingle_backfilled": {"$ne": True}, **missing},
        {"content": 1})
    async for c in cursor:
        # 守卫条件：并发归档已写新哈希时不覆盖（防旧正文哈希写回）
        res = await db.col("chapters").update_one(
            {"_id": c["_id"], "shingle_backfilled": {"$ne": True}, **missing},
            {"$set": {"shingle_hashes": shingle_hashes(c.get("content", "")),
                      "shingle_backfilled": True}})
        count += res.matched_count
    return count


async def _originality_candidates(db: Database, project_id: str, chapter_number: int,
                                  current_hashes: list[int]) -> tuple[list[dict], list[dict]]:
    """按 shingle_hashes 索引只取与本章有片段重合的候选章节（不拉正文）。"""
    await _backfill_shingle_hashes(db)

    async def _fetch(query: dict) -> list[dict]:
        # 聚合层只回交集大小与对方哈希总数，不回完整哈希数组（体积大于正文）
        pipeline = [
            {"$match": query},
            {"$project": {"project_id": 1, "chapter_number": 1, "title": 1,
                          "overlap_count": {"$size": {"$setIntersection": ["$shingle_hashes", current_hashes]}},
                          "hash_count": {"$size": {"$ifNull": ["$shingle_hashes", []]}}}}]
        return [{"chapter_id": c["_id"], "project_id": c.get("project_id"),
                 "chapter_number": c.get("chapter_number"), "title": c.get("title"),
                 "overlap_count": c.get("overlap_count", 0), "hash_count": c.get("hash_count", 0)}
                async for c in db.col("chapters").aggregate(pipeline)]

    own, other = await asyncio.gather(
        _fetch({"project_id": project_id, "chapter_number": {"$ne": chapter_number},
                "status": {"$in": ARCHIVED_STATUSES},
                "shingle_hashes": {"$in": current_hashes}}),
        _fetch({"project_id": {"$ne": project_id},
                "status": {"$in": ARCHIVED_STATUSES},
                "shingle_hashes": {"$in": current_hashes}}),
    )
    return own, other


async def _upsert_preserve(db: Database, col: str, doc: dict,
                           preserve: tuple = ()) -> None:
    """upsert 但保留人工字段（resolution/created_at），不被重跑覆盖。"""
    set_doc = {k: v for k, v in doc.items() if k not in ("_id", "created_at", *preserve)}
    on_insert = {"_id": doc["_id"], "created_at": doc.get("created_at") or now()}
    for k in preserve:
        on_insert[k] = doc.get(k)
    await db.col(col).update_one({"_id": doc["_id"]},
                                 {"$set": set_doc, "$setOnInsert": on_insert},
                                 upsert=True)


# ==================== 严重超量自动拆章 ====================
def find_split_point(text: str, *, word_count_min: int, word_count_max: int,
                     tolerance_ratio: float = 1.15) -> dict | None:
    """在段落（优先场景分隔）边界找拆分点；两部分都须 >= word_count_min。

    评分：越接近对半越好；前半超过容忍上限加重惩罚；后半以场景分隔符
    （*** / --- / ···）开头加分。找不到合格点返回 None（不强拆）。
    """
    import re as _re
    paras = [p.strip() for p in _re.split(r"\n\s*\n", (text or "").strip()) if p.strip()]
    if len(paras) < 2:
        return None
    counts = [count_cjk_words(p) for p in paras]
    total = sum(counts)
    tolerated = int(word_count_max * max(1.0, tolerance_ratio)) if word_count_max else total
    best = None
    acc = 0
    for i in range(1, len(paras)):
        acc += counts[i - 1]
        rest = total - acc
        if acc < word_count_min or rest < word_count_min:
            continue
        score = abs(acc - total / 2)
        if acc > tolerated:
            score += (acc - tolerated) * 2
        if _re.match(r"^(\*{3,}|-{3,}|·{3,}|…{2,})\s*$", paras[i].splitlines()[0].strip()):
            score -= 500  # 场景分隔处是天然拆分点
        if best is None or score < best[0]:
            best = (score, i, acc, rest)
    if best is None:
        return None
    _, i, acc, rest = best
    return {"part1": "\n\n".join(paras[:i]), "part2": "\n\n".join(paras[i:]),
            "paragraph_index": i, "part1_words": acc, "part2_words": rest}


async def maybe_split_chapter(db: Database, project: dict, chapter_id: str,
                              chapter_number: int, checkpoint: dict,
                              settings: dict, task_id: str,
                              save_callback=None, fencing: dict | None = None) -> dict:
    """严重超量（>= max*split_ratio）自动拆章。返回 {"action": ...}。

    action: none（未达阈值）/ blocked（无法安全顺延或无合格拆分点，留痕后
    走正常审查返工）/ split（已拆，checkpoint 已更新为前半部分新版本）。
    安全边界：后续已有任何章节文档（尤其已归档/已发布绝不改号）或后续章
    任务正在执行时不拆；仅顺延后续章节计划与待排队（PENDING）任务，
    目标总章数 +1。幂等：chapter_splits 确定性记录分步标记，崩溃重入续做
    不重复顺延/不重复建章。拆出的后半章自带正文版本与拆分计划，
    由独立任务走完整审查/记忆/归档，记忆与伏笔随各自章节归档处理。
    """
    text = checkpoint.get("current_content") or ""
    wc = count_cjk_words(text)
    wc_max = int(settings.get("word_count_max", 6000) or 0)
    wc_min = int(settings.get("word_count_min", 2000) or 0)
    split_ratio = float(settings.get("word_count_split_ratio") or 1.5)
    tolerance = float(settings.get("word_count_tolerance_ratio") or 1.15)
    if not wc_max or wc < wc_max * split_ratio:
        return {"action": "none", "word_count": wc}
    project_id = project["_id"]
    ver_no = int(checkpoint.get("current_version_number", 1))
    split_id = _det_id("split_", chapter_id, checkpoint.get("current_version_id") or ver_no)
    record = await db.col("chapter_splits").find_one({"_id": split_id})
    if record and record.get("status") == "completed":
        # 崩溃在拆章完成与 checkpoint 保存之间：切到已落的前半版本，不重复拆
        part1_ver = await db.col("chapter_versions").find_one(
            {"chapter_id": chapter_id, "version_number": ver_no + 1,
             "source": "auto_split"})
        if part1_ver and checkpoint.get("current_version_id") != part1_ver["_id"]:
            checkpoint.update({
                "current_content": part1_ver.get("content", ""),
                "current_version_id": part1_ver["_id"],
                "current_version_number": ver_no + 1,
                "split_record_id": split_id,
                "split_to_chapter": record.get("new_chapter_number")})
            return {"action": "split", "record_id": split_id,
                    "new_chapter_number": record.get("new_chapter_number"),
                    "reason": record.get("reason", "")}
        return {"action": "already", "record": record}
    if checkpoint.get("split_blocked_version") == ver_no and not record:
        return {"action": "blocked", "reason": checkpoint.get("split_blocked_reason", "")}

    async def _blocked(reason: str) -> dict:
        doc = {"_id": split_id, "project_id": project_id, "chapter_id": chapter_id,
               "chapter_number": chapter_number, "source_version": ver_no,
               "source_word_count": wc, "status": "blocked", "reason": reason,
               "created_at": (record or {}).get("created_at") or now(), "updated_at": now()}
        await db.col("chapter_splits").update_one(
            {"_id": split_id}, {"$set": doc}, upsert=True)
        await db.col("chapters").update_one(
            {"_id": chapter_id, "status": {"$nin": ARCHIVED_STATUSES}}, {"$set": {
            "auto_split": {"status": "blocked", "reason": reason,
                           "source_word_count": wc, "at": now()},
            "updated_at": now()}})
        await db.log("chapter_split", f"第{chapter_number}章严重超量（{wc} 字）未自动拆章：{reason}",
                     level="WARNING", project_id=project_id, task_id=task_id)
        checkpoint["split_blocked_version"] = ver_no
        checkpoint["split_blocked_reason"] = reason
        return {"action": "blocked", "reason": reason}

    # 后续章节已存在（任何状态）则无法安全顺延：已归档/已发布绝不改号，
    # 草稿/失败章改号会牵连版本/记忆/发布记录，一律不拆、留痕等人工。
    later = await db.col("chapters").find_one(
        {"project_id": project_id, "chapter_number": {"$gt": chapter_number}},
        {"chapter_number": 1, "status": 1}, sort=[("chapter_number", 1)])
    if later and not (record and record.get("status") == "in_progress"):
        return await _blocked(
            f"后续第{later['chapter_number']}章已存在（状态 {later.get('status')}），"
            "无法安全顺延章号，需人工处理")
    active_later = await db.col("agent_tasks").find_one({
        "project_id": project_id, "task_type": "write_chapter",
        "payload.chapter_number": {"$gt": chapter_number},
        "status": {"$in": ["RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED"]},
        "_id": {"$ne": task_id}})
    if active_later and not (record and record.get("status") == "in_progress"):
        return await _blocked("后续章节任务正在执行，无法安全顺延章号，需人工处理")

    point = find_split_point(text, word_count_min=wc_min, word_count_max=wc_max,
                             tolerance_ratio=tolerance)
    if not point:
        return await _blocked(
            f"找不到两部分都不少于 {wc_min} 字的段落边界拆分点，走正常返工压缩")

    title = checkpoint.get("current_title") or f"第{chapter_number}章"
    new_number = chapter_number + 1
    new_chapter_id = _det_id("chap_", project_id, new_number)
    reason = (f"正文 {wc} 字达到严重超量阈值（目标上限 {wc_max} 字 × {split_ratio}），"
              f"在第{point['paragraph_index']}段后拆分：前半 {point['part1_words']} 字留本章，"
              f"后半 {point['part2_words']} 字顺延为第{new_number}章")
    if not record or record.get("status") == "blocked":
        record = {"_id": split_id, "project_id": project_id, "chapter_id": chapter_id,
                  "chapter_number": chapter_number, "source_version": ver_no,
                  "source_word_count": wc, "status": "in_progress", "reason": reason,
                  "new_chapter_id": new_chapter_id, "new_chapter_number": new_number,
                  "part1_words": point["part1_words"], "part2_words": point["part2_words"],
                  "plans_shifted": False, "tasks_shifted": False, "target_incremented": False, "volumes_shifted": False,
                  "created_at": (record or {}).get("created_at") or now(), "updated_at": now()}
        await db.col("chapter_splits").update_one(
            {"_id": split_id}, {"$set": record}, upsert=True)

    async def _mark(field: str):
        record[field] = True
        await db.col("chapter_splits").update_one(
            {"_id": split_id}, {"$set": {field: True, "updated_at": now()}})

    # 1) 顺延后续计划（降序逐个 +1 防唯一索引冲突）；拆分计划随后插入 new_number
    if not record.get("plans_shifted"):
        plans = [p async for p in db.col("chapter_plans").find(
            {"project_id": project_id, "chapter_number": {"$gt": chapter_number},
             "split_shifted_by": {"$ne": split_id}},
            {"chapter_number": 1}).sort("chapter_number", -1)]
        for p in plans:
            # 每条顺延带 split_id CAS 标记：动作后崩溃、标记未落也不重复顺延
            await db.col("chapter_plans").update_one(
                {"_id": p["_id"], "chapter_number": p["chapter_number"],
                 "split_shifted_by": {"$ne": split_id}},
                {"$set": {"chapter_number": int(p["chapter_number"]) + 1,
                          "split_shifted_by": split_id, "updated_at": now()}})
        await _mark("plans_shifted")
    # 2) 顺延待排队任务（仅 PENDING；执行中的已在上面拦截）
    if not record.get("tasks_shifted"):
        pending = [t async for t in db.col("agent_tasks").find({
            "project_id": project_id, "task_type": "write_chapter", "status": "PENDING",
            "payload.chapter_number": {"$gt": chapter_number}, "_id": {"$ne": task_id},
            "split_shifted_by": {"$ne": split_id}})]
        for t in pending:
            old_n = int(t["payload"]["chapter_number"])
            upd = {"payload.chapter_number": old_n + 1, "split_shifted_by": split_id,
                   "updated_at": now()}
            if t.get("idempotency_key") == f"auto-write:{old_n}":
                upd["idempotency_key"] = f"auto-write:{old_n + 1}"
            guard = {"_id": t["_id"], "status": "PENDING",
                     "payload.chapter_number": old_n,
                     "split_shifted_by": {"$ne": split_id}}
            try:
                await db.col("agent_tasks").update_one(guard, {"$set": upd})
            except DuplicateKeyError:
                upd.pop("idempotency_key", None)
                await db.col("agent_tasks").update_one(guard, {"$set": upd})
        await _mark("tasks_shifted")
    # 3) 目标总章数 +1（拆一章多一章；0/未设不处理）
    if not record.get("target_incremented"):
        # 原子抢占：标记与 +1 同一 update，崩溃在标记落库前也不重复 +1
        claim = {"_id": project_id, "split_target_incremented_by": {"$ne": split_id}}
        if int(project.get("target_chapters") or 0) > 0:
            res = await db.col("projects").update_one(
                claim, {"$inc": {"target_chapters": 1},
                        "$set": {"split_target_incremented_by": split_id,
                                 "updated_at": now()}})
            if res.matched_count:
                project["target_chapters"] = int(project["target_chapters"]) + 1
        else:
            await db.col("projects").update_one(
                claim, {"$set": {"split_target_incremented_by": split_id,
                                 "updated_at": now()}})
        await _mark("target_incremented")
    # 3b) 卷范围随章号顺延（后半留原卷，所在卷结束章+1、后续卷整体+1；
    # 标记与写入同一 update 原子抢占，崩溃重入不重复顺延）
    if not record.get("volumes_shifted"):
        proj_now = await db.col("projects").find_one({"_id": project_id})
        if proj_now and proj_now.get("volumes"):
            adjusted = adjust_volumes_for_split(
                project_volumes(proj_now), chapter_number)
            await db.col("projects").update_one(
                {"_id": project_id, "split_volumes_shifted_by": {"$ne": split_id}},
                {"$set": {"volumes": adjusted,
                          "split_volumes_shifted_by": split_id,
                          "updated_at": now()}})
        await _mark("volumes_shifted")
    # 4) 拆分计划（由拆分内容生成，不编造剧情：概要取后半开头，标记待策划细化）
    excerpt = point["part2"].replace("\n", " ")[:120]
    await db.col("chapter_plans").update_one(
        {"project_id": project_id, "chapter_number": new_number},
        {"$setOnInsert": {
            "_id": _det_id("plan_", project_id, new_number, "split"),
            "project_id": project_id, "chapter_number": new_number,
            "title": f"{title}（续）",
            "goal": f"承接第{chapter_number}章拆分出的后半部分，审查通过后归档",
            "summary": f"由第{chapter_number}章严重超量自动拆分生成，开头：{excerpt}",
            "scenes": [], "key_events": [], "character_focus": [],
            "foreshadow_actions": [], "ending_hook": "",
            "status": "planned", "source": "auto_split",
            "split_from_chapter": chapter_number,
            "created_at": now(), "updated_at": now()}},
        upsert=True)
    # 5) 后半章正文版本 + 章节文档（确定性 ID，重复触发复用）
    _src_ver = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "version_number": ver_no},
        {"model_attribution": 1})
    _split_attr = (_src_ver or {}).get("model_attribution")
    new_ver = await _add_version(db, new_chapter_id, project_id, new_number, 1,
                                 f"{title}（续）", point["part2"], "auto_split", task_id,
                                 {"split_from_chapter": chapter_number,
                                  "split_source_version": ver_no,
                                  "model_attribution": _split_attr},
                                 fencing=fencing)
    _existing_new = await db.col("chapters").find_one({"_id": new_chapter_id})
    if _existing_new and _existing_new.get("status") in ARCHIVED_STATUSES:
        # 重入时后半章已归档/待发布/已发布：绝不降级回 REVIEWING
        pass
    else:
        try:
            await db.col("chapters").update_one(
        {"_id": new_chapter_id, "status": {"$nin": ARCHIVED_STATUSES}},
        {"$set": {"project_id": project_id, "chapter_number": new_number,
                  "title": new_ver.get("title", f"{title}（续）"),
                  "content": new_ver.get("content", point["part2"]),
                  "word_count": count_cjk_words(new_ver.get("content", point["part2"])),
                  "status": "REVIEWING", "current_version_id": new_ver["_id"],
                  "version_count": 1, "updated_at": now(),
                  "auto_split": {"status": "split_in", "from_chapter": chapter_number,
                                 "reason": reason, "source_word_count": wc, "at": now()}},
         "$setOnInsert": {"created_at": now(), "summary": "", "characters": [],
                          "events": [], "character_changes": [], "timeline_changes": [],
                          "foreshadow_changes": [], "review_ids": [], "model_records": [],
                          "originality_check_id": None, "compliance_check_id": None,
                          "archive_path": None, "publish_status": "not_ready"}},
        upsert=True)
        except DuplicateKeyError:
            pass  # 并发已建后半章（含已归档），不降级
    # 6) 前半部分落为本章新版本，checkpoint 切换过去继续审查
    part1_ver_no = ver_no + 1
    part1_ver = await _add_version(db, chapter_id, project_id, chapter_number,
                                   part1_ver_no, title, point["part1"], "auto_split",
                                   task_id, {"split_to_chapter": new_number,
                                             "split_source_version": ver_no,
                                             "model_attribution": _split_attr},
                                   fencing=fencing)
    checkpoint.update({
        "current_content": part1_ver.get("content", point["part1"]),
        "current_version_id": part1_ver["_id"],
        "current_version_number": part1_ver_no,
        "split_record_id": split_id,
        "split_to_chapter": new_number,
    })
    _hist = checkpoint.setdefault("version_history", [])
    if part1_ver["_id"] not in _hist:
        _hist.append(part1_ver["_id"])
    await db.col("chapters").update_one(
        {"_id": chapter_id, "status": {"$nin": ARCHIVED_STATUSES}}, {"$set": {
        "content": checkpoint["current_content"],
        "word_count": count_cjk_words(checkpoint["current_content"]),
        "current_version_id": part1_ver["_id"], "version_count": part1_ver_no,
        "auto_split": {"status": "split_out", "to_chapter": new_number,
                       "reason": reason, "source_word_count": wc, "at": now()},
        "updated_at": now()}})
    # 7) 后半章独立生产任务（幂等键防重复排队）；走完整审查/记忆/归档
    if save_callback is not None:
        await save_callback()  # enqueue 前先落检查点，崩溃重入不重复拆
    new_task, _created = await enqueue_task(
        db, project_id, "write_chapter", {"chapter_number": new_number},
        priority=5, idempotency_key=f"auto-split:{split_id}",
        parent_task_id=task_id)
    if _created:
        # 拆出的后半章计入自动续写本轮计数（开启时；不超过上限）
        proj_now = await db.col("projects").find_one(
            {"_id": project_id},
            {"auto_continue": 1, "auto_continue_max_chapters": 1})
        if proj_now and proj_now.get("auto_continue"):
            await db.col("projects").update_one(
                {"_id": project_id, "auto_continue": True,
                 "auto_continue_count": {
                     "$lt": int(proj_now.get("auto_continue_max_chapters") or 0)}},
                {"$inc": {"auto_continue_count": 1}, "$set": {"updated_at": now()}})
    await db.col("chapter_splits").update_one(
        {"_id": split_id},
        {"$set": {"status": "completed", "new_task_id": new_task["_id"],
                  "updated_at": now()}})
    await db.log("chapter_split", f"第{chapter_number}章已自动拆章：{reason}",
                 project_id=project_id, task_id=task_id)
    return {"action": "split", "record_id": split_id, "new_chapter_id": new_chapter_id,
            "new_chapter_number": new_number, "new_task_id": new_task["_id"],
            "reason": reason}


def _protected_terms(ctx: dict) -> list[str]:
    """专名表：人物名/地点/组织/规则名，校对不自动改动。"""
    terms: list[str] = []
    for c in ctx.get("characters", []) or []:
        if c.get("name"):
            terms.append(str(c["name"]))
    bible = ctx.get("bible") or {}
    for key in ("locations", "organizations", "rules"):
        for item in bible.get(key) or []:
            if isinstance(item, dict) and item.get("name"):
                terms.append(str(item["name"]))
            elif isinstance(item, str) and len(item) <= 12:
                terms.append(item)
    return list(dict.fromkeys(terms))


def _protagonist_names(ctx: dict) -> list[str]:
    names = [c["name"] for c in ctx.get("characters", []) or []
             if c.get("role") == "主角" and c.get("name")]
    if not names and ctx.get("characters"):
        names = [ctx["characters"][0]["name"]]
    return names


async def produce_chapter(db: Database, task: dict) -> dict:
    """章节生产主流程。每完成一个阶段即持久化 checkpoint，服务重启后可从中断处继续。"""
    settings = await db.get_settings()
    task_id = task["_id"]
    project_id = task["project_id"]
    chapter_number = int(task["payload"].get("chapter_number") or 1)
    checkpoint: dict = dict(task.get("checkpoint") or {})
    max_rework = int(task.get("max_rework") or settings.get("max_rework_rounds", 3))
    pass_score = float(settings.get("quality_pass_score", 85))
    wc_min = int(settings.get("word_count_min", 2000))
    wc_max = int(settings.get("word_count_max", 6000) or 0)

    owner = task.get("locked_by")
    token = task.get("execution_token")

    def _expect() -> dict | None:
        expect = {}
        if owner:
            expect["locked_by"] = owner
        if token:
            expect["execution_token"] = token
        return expect or None

    async def save(**fields):
        await _save_checkpoint(db, task_id, checkpoint, locked_by=owner,
                               execution_token=token, **fields)

    async def check_point():
        await _pause_if_requested(db, task_id, locked_by=owner,
                                  execution_token=token)

    async def finish_auto_continue():
        # 章节定稿后先评估分数趋势守卫（触发诊断/观察解除/升级），
        # 再排自动续写，下一章生产时自动应用策略；守卫失败不拖垮章节。
        try:
            await evaluate_score_guard(db, project_id,
                                       upto_chapter=chapter_number,
                                       task_id=task_id)
        except Exception:
            logger.exception("score guard evaluation failed")
        # 先落 pending 再尝试排队；排队失败不拖垮已完成章节，worker 补触发
        try:
            await mark_auto_continue_pending(db, project_id, chapter_number,
                                             parent_task_id=task_id)
            await maybe_auto_continue(db, project_id, chapter_number,
                                      parent_task_id=task_id)
        except Exception:
            logger.exception("auto-continue enqueue failed; pending marker kept")

    async def transition(to_status: str, reason: str, **extra):
        nonlocal task
        fresh = await _refresh_task(db, task_id)
        ok = await db.transition_task(fresh, to_status, reason, extra_set=extra or None,
                                      expect=_expect())
        if (owner or token) and not ok:
            raise LeaseLost("任务租约已转移，旧执行体中止")
        task = await _refresh_task(db, task_id)
        if to_status in ("PUBLISH_PENDING", "PUBLISHED", "FAILED", "QUARANTINED"):
            _fq: dict = {"_id": task_id}
            if owner:
                _fq["locked_by"] = owner
            if token:
                _fq["execution_token"] = token
            await db.col("agent_tasks").update_one(_fq, {"$set": {"finished_at": now()}})

    # 幂等：已归档/待发布/已发布的章节不重复生产
    existing = await db.col("chapters").find_one({"project_id": project_id, "chapter_number": chapter_number})
    # 从 memory/archive/publish_prep 断点恢复时章节可能已 ARCHIVED，不能在此跳过，
    # 否则发布队列永远补不上；这些阶段本身幂等，继续走完即可。
    if existing and existing.get("status") == "PUBLISHED":
        # 已发布章节任何断点重入都不得降级
        checkpoint["stage"] = "done"
        await save()
        await transition("PUBLISHED", "章节已发布，幂等跳过")
        await finish_auto_continue()
        return {"skipped": True, "chapter_id": existing["_id"], "status": "PUBLISHED"}
    if (existing and existing.get("status") in ("ARCHIVED", "PUBLISH_PENDING")
            and checkpoint.get("stage") not in ("memory", "archive", "publish_prep")):
        final_status = existing.get("status")
        checkpoint["stage"] = "done"
        await save()
        _rq: dict = {"_id": task_id}
        if owner:
            _rq["locked_by"] = owner
        if token:
            _rq["execution_token"] = token
        await db.col("agent_tasks").update_one(_rq, {"$set": {
            "result": {"chapter_id": existing["_id"], "chapter_number": chapter_number, "already_produced": True}}})
        await transition(final_status, "章节已存在，幂等跳过重复生产")
        await finish_auto_continue()
        return {"skipped": True, "chapter_id": existing["_id"], "status": final_status}

    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    if existing and existing.get("status") == "QUARANTINED":
        # Qin 定版全程不人工：存量隔离章节直接重新生产，返工后选优处置
        await db.col("chapters").update_one(
            {"_id": existing["_id"], "status": "QUARANTINED"},
            {"$set": {"status": "REVIEWING", "publish_status": "draft",
                      "updated_at": now()}})
        if checkpoint.get("stage") in ("quarantined", "failed"):
            checkpoint.update({"stage": "review", "rework_count": 0, "round": 0})

    # 新章节用确定性 ID：草稿版本已落库但章节文档未建时崩溃，重跑仍是同一 chapter_id
    chapter_id = existing["_id"] if existing else _det_id("chap_", project_id, chapter_number)

    # checkpoint 残缺自愈：阶段需要正文但 current_content 缺失/脏类型时，
    # 从最新版本/章节正文恢复；无可恢复正文则回退到 draft 重新生成，
    # 绝不因残缺 checkpoint 崩溃或把空稿送审。
    for _k in ("round", "rework_count", "current_version_number"):
        _v = checkpoint.get(_k)
        if _v is not None and (isinstance(_v, bool)
                               or not isinstance(_v, (int, float))
                               or not math.isfinite(float(_v))):
            checkpoint[_k] = 0
    if checkpoint.get("stage") in ("review", "revising", "memory",
                                   "archive", "publish_prep") \
            and not (isinstance(checkpoint.get("current_content"), str)
                     and checkpoint["current_content"].strip()):
        _ver = None
        if checkpoint.get("current_version_id"):
            _ver = await db.col("chapter_versions").find_one(
                {"_id": checkpoint["current_version_id"]})
        if not _ver:
            _ver = await db.col("chapter_versions").find_one(
                {"chapter_id": chapter_id}, sort=[("version_number", -1)])
        if _ver and (_ver.get("content") or "").strip():
            checkpoint["current_content"] = _ver["content"]
            checkpoint["current_title"] = _ver.get("title") or checkpoint.get("current_title") or ""
            checkpoint["current_version_id"] = _ver["_id"]
            checkpoint["current_version_number"] = int(_ver.get("version_number") or 1)
            if checkpoint.get("stage") in ("memory", "archive", "publish_prep") \
                    and not checkpoint.get("memory"):
                checkpoint["stage"] = "review"
            await save()
        elif existing and (existing.get("content") or "").strip():
            checkpoint["current_content"] = existing["content"]
            checkpoint["current_title"] = existing.get("title") or ""
            checkpoint["current_version_number"] = int(
                existing.get("version_count") or 1)
            checkpoint["stage"] = "review"
            await save()
        else:
            checkpoint.update({"stage": "draft", "round": 0, "rework_count": 0})
            checkpoint.pop("current_content", None)
            await save()
    if checkpoint.get("stage") not in (
            None, "start", "context", "scene_plan", "draft", "review",
            "revising", "memory", "archive", "publish_prep", "done",
            "quarantined", "failed"):
        # 未知阶段：有正文续审，无正文从上下文重走，不丢返工成果
        checkpoint["stage"] = "review" if (
            isinstance(checkpoint.get("current_content"), str)
            and checkpoint["current_content"].strip()) else "context"
        await save()

    # 终态/失败断点显式处理，不落入未知阶段重置丢弃返工成果
    _stage0 = checkpoint.get("stage")
    if _stage0 == "done":
        # done 为终态：崩溃在 save(done) 与 transition 之间时补齐任务终态，
        # 不重置重跑、不停留在 RUNNING
        final = (existing or {}).get("status")
        if final not in ("ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"):
            final = "PUBLISH_PENDING"
        await transition(final, "检查点已完成，补齐任务终态")
        await finish_auto_continue()
        return checkpoint.get("result") or {"done": True, "chapter_id": chapter_id}
    if _stage0 == "quarantined":
        # 同上：隔离检查点转为从审查继续自动处置，不停人工
        checkpoint.update({"stage": "review", "rework_count": 0, "round": 0})
        await save()
    if _stage0 == "failed":
        # 人工重试：保留最新返工稿，从审查继续并重置返工计数
        checkpoint.update({"stage": "review", "rework_count": 0, "round": 0})
        await save()
        if existing and existing.get("status") == "FAILED":
            await db.col("chapters").update_one(
                {"_id": chapter_id, "status": "FAILED"},
                {"$set": {"status": "REVIEWING", "updated_at": now()}})

    async def apply_score_guard(ctx: dict) -> dict:
        """生产前应用分数趋势守卫策略到上下文（幂等留痕，失败不阻断生产）。"""
        try:
            guard = await prepare_score_guard_for_chapter(
                db, project_id, chapter_number, task_id=task_id)
        except Exception:
            logger.exception("score guard prepare failed")
            guard = None
        if guard:
            ctx["score_guard"] = guard
            checkpoint["score_guard"] = {
                "event_id": guard["event_id"], "level": guard["level"],
                "backup_model_id": guard.get("backup_model_id")}
        return ctx

    try:
        while True:
            await check_point()
            stage = checkpoint.get("stage", "start")
            ctx = await apply_score_guard(
                await build_chapter_context(db, project_id, chapter_number))

            # ---------- 1. 获取上下文 + 确保章节计划 ----------
            if stage in ("start", "context"):
                await _ensure_chapter_plan(db, project, chapter_number, task_id)
                ctx = await apply_score_guard(
                    await build_chapter_context(db, project_id, chapter_number))
                if not ctx.get("chapter_plan"):
                    raise LLMError("无法获取本章剧情计划")
                checkpoint["stage"] = "scene_plan"
                await save()
                stage = "scene_plan"

            # ---------- 2. 场景计划 ----------
            if stage == "scene_plan":
                _has_version = await db.col("chapter_versions").find_one(
                    {"chapter_id": chapter_id}, {"_id": 1})
                if _has_version:
                    # 已有正文（拆章后半/失败章续审）：跳过场景计划直接续审最新版
                    checkpoint["stage"] = "draft"
                    await save()
                    stage = "draft"
                elif not checkpoint.get("scene_plan"):
                    sp = await scene_plan_agent(db, ctx, task_id)
                    if isinstance(sp, dict):
                        checkpoint["scene_plan_attribution"] = sp.pop(
                            "_model_attribution", None)
                    checkpoint["scene_plan"] = sp.get("scenes", []) if isinstance(sp, dict) else sp
                    await save()
                checkpoint["stage"] = "draft"
                await save()
                stage = "draft"

            # ---------- 3. 主笔生成正文（草稿） ----------
            if stage == "draft":
                scene_plan = {"scenes": checkpoint.get("scene_plan", [])}
                # 已有版本时从最新版本续审：本任务崩溃重入复用自己落的版本，
                # 新任务面对失败章续审最新返工稿，绝不回退 v1 重演旧稿。
                _latest_ver = await db.col("chapter_versions").find_one(
                    {"chapter_id": chapter_id}, sort=[("version_number", -1)])
                if _latest_ver:
                    ver = _latest_ver
                    draft = {"title": ver.get("title", ""), "content": ver.get("content", "")}
                    ver_no = int(ver.get("version_number") or 1)
                else:
                    draft = await writer_agent(
                        db, ctx, scene_plan, task_id,
                        model_id=(ctx.get("score_guard") or {}).get("backup_model_id"))
                    ver = await _add_version(db, chapter_id, project_id, chapter_number, 1,
                                             draft["title"], draft["content"], "draft", task_id,
                                             {"model_attribution": draft.get("model_attribution"),
                                              "scene_plan_attribution": checkpoint.get("scene_plan_attribution")},
                                             fencing=_expect())
                    if ver.get("content") != draft["content"]:
                        # v1 被并发其他任务占用：新稿落到最新版之后，不冒充旧稿
                        _lv = await db.col("chapter_versions").find_one(
                            {"chapter_id": chapter_id}, sort=[("version_number", -1)])
                        ver_no = int(_lv.get("version_number") or 1) + 1
                        ver = await _add_version(db, chapter_id, project_id, chapter_number,
                                                 ver_no, draft["title"], draft["content"],
                                                 "draft", task_id,
                                                 {"model_attribution": draft.get("model_attribution")},
                                                 fencing=_expect())
                    else:
                        ver_no = 1
                    draft = {**draft, "title": ver.get("title", draft["title"]),
                             "content": ver.get("content", draft["content"])}
                content = draft["content"]
                checkpoint.update({"stage": "review", "current_title": draft["title"],
                                   "current_content": content,
                                   "current_version_id": ver["_id"],
                                   "current_version_number": ver_no,
                                   "round": 0, "rework_count": 0,
                                   "version_history": [ver["_id"]]})
                base_set = {"project_id": project_id, "chapter_number": chapter_number,
                            "title": draft["title"], "content": content,
                            "word_count": count_cjk_words(content),
                            "status": "REVIEWING", "current_version_id": ver["_id"],
                            "version_count": ver_no, "updated_at": now()}
                _ch = await db.col("chapters").find_one({"_id": chapter_id}, {"status": 1})
                if _ch:
                    await db.col("chapters").update_one(
                        {"_id": chapter_id, "status": {"$nin": ARCHIVED_STATUSES}},
                        {"$set": base_set})
                else:
                    await db.col("chapters").update_one(
                        {"_id": chapter_id},
                        {"$set": base_set,
                         "$setOnInsert": {"created_at": now(), "summary": "",
                                          "characters": [], "events": [],
                                          "character_changes": [],
                                          "timeline_changes": [], "foreshadow_changes": [],
                                          "review_ids": [], "model_records": [],
                                          "originality_check_id": None,
                                          "compliance_check_id": None,
                                          "archive_path": None,
                                          "publish_status": "not_ready"}},
                        upsert=True)
                await save()
                stage = "review"

            # ---------- 4. 审查 / 返工循环 ----------
            while checkpoint.get("stage") in ("review", "revising"):
                await check_point()
                # ---- 返工 / 低分达标自动润色 ----
                if checkpoint.get("stage") == "revising":
                    _is_polish = bool(checkpoint.get("soft_polish_pending"))
                    rnd = int(checkpoint.get("rework_count", 0)) + 1
                    ver_no = int(checkpoint.get("current_version_number", 1)) + 1
                    _existing_ver = await db.col("chapter_versions").find_one(
                        {"chapter_id": chapter_id, "version_number": ver_no})
                    _reuse = _existing_ver and (
                        _existing_ver.get("task_id") == task_id
                        or _existing_ver.get("source") == "auto_split")
                    if _reuse:
                        draft = {"title": _existing_ver.get("title", ""),
                                 "content": _existing_ver.get("content", ""), "changes": []}
                        ver = _existing_ver
                    else:
                        if _existing_ver:
                            # 目标版本号被其他任务旧稿占用：修订稿落最新版之后，
                            # 不重演旧返工稿
                            _lv = await db.col("chapter_versions").find_one(
                                {"chapter_id": chapter_id},
                                sort=[("version_number", -1)])
                            ver_no = max(ver_no, int(_lv.get("version_number") or 0) + 1)
                        draft = await reviser_agent(db, ctx, checkpoint["current_content"],
                                                    checkpoint.get("pending_issues", []), rnd, task_id,
                                                    polish=_is_polish)
                        _ver_extra = {"round": rnd, "polish": _is_polish,
                                      "model_attribution": draft.get("model_attribution"),
                                      "changes": draft.get("changes", []),
                                      "addressed_issues": checkpoint.get("pending_issues", [])}
                        ver = await _add_version(
                            db, chapter_id, project_id, chapter_number, ver_no,
                            draft["title"], draft["content"], "revision", task_id,
                            _ver_extra, fencing=_expect())
                        if ver.get("content") != draft["content"]:
                            _lv = await db.col("chapter_versions").find_one(
                                {"chapter_id": chapter_id},
                                sort=[("version_number", -1)])
                            ver_no = int(_lv.get("version_number") or ver_no) + 1
                            ver = await _add_version(
                                db, chapter_id, project_id, chapter_number, ver_no,
                                draft["title"], draft["content"], "revision", task_id,
                                _ver_extra, fencing=_expect())
                    draft = {**draft, "title": ver.get("title", draft["title"]),
                             "content": ver.get("content", draft["content"])}
                    # 返工逐条关闭验证 + 无效返工相似度：旧问题 evidence/错别字
                    # 原文仍在新稿、或新稿与旧稿几乎 identical，均记确定性 major
                    _old_text = checkpoint.get("current_content") or ""
                    _pending = checkpoint.get("pending_issues", []) or []
                    _rev_det: list[dict] = []
                    if _old_text and _pending:
                        _old_h = set(shingle_hashes(_old_text))
                        _new_h = set(shingle_hashes(draft["content"]))
                        # Jaccard：删掉问题段落的新稿是旧稿子集，containment=1
                        # 会误判无效返工；Jaccard 能区分实质删改
                        _sim = len(_old_h & _new_h) / len(_old_h | _new_h) \
                            if (_old_h | _new_h) else 1.0
                        if _sim >= 0.985:
                            _rev_det.append({
                                "type": "返工无效", "severity": "major",
                                "evidence": f"修订稿与返工前正文相似度 {_sim:.3f}，几乎未修改",
                                "location": "全章", "evidence_verified": True,
                                "suggestion": "请实质修改审稿指出的问题，不要原样交回"})
                        for _it in _pending:
                            if _it.get("severity") not in ("critical", "major"):
                                continue
                            _probe = str(_it.get("original") or "").strip() \
                                if checks.is_typo_issue(_it) else str(_it.get("evidence") or "").strip()
                            if len(_probe) >= 6 and _probe in draft["content"]:
                                _rev_det.append({
                                    "type": "返工未关闭", "severity": "major",
                                    "evidence": _probe[:100], "location": _it.get("location", ""),
                                    "evidence_verified": True,
                                    "suggestion": f"上一轮问题（{_it.get('type')}）原文仍在修订稿中，请逐条关闭：{_it.get('suggestion', '')}"})
                    checkpoint["revision_det_issues"] = _rev_det[:10]
                    if _is_polish:
                        checkpoint.pop("soft_polish_pending", None)
                        checkpoint["soft_polish_review"] = True
                    checkpoint.update({"current_title": draft["title"], "current_content": draft["content"],
                                       "current_version_id": ver["_id"], "current_version_number": ver_no,
                                       "rework_count": (int(checkpoint.get("rework_count", 0))
                                                        if _is_polish else rnd),
                                       "pending_issues": [], "stage": "review"})
                    _hist = checkpoint.setdefault("version_history", [])
                    if ver["_id"] not in _hist:
                        _hist.append(ver["_id"])
                    _wr = await db.col("chapters").update_one(
                        {"_id": chapter_id,
                         "status": {"$nin": ARCHIVED_STATUSES + ["QUARANTINED"]}},
                        {"$set": {
                            "title": draft["title"], "content": draft["content"],
                            "word_count": count_cjk_words(draft["content"]),
                            "current_version_id": ver["_id"],
                            "version_count": ver_no, "status": "RUNNING",
                            "updated_at": now()}})
                    if _wr.matched_count == 0:
                        raise LeaseLost("章节已被其他执行体定稿，旧执行体中止写回")
                    await save()
                    if _is_polish:
                        await db.transition_task(await _refresh_task(db, task_id), "RUNNING",
                                                 f"低分达标自动润色完成（v{ver_no}），重新进入审查",
                                                 expect=_expect())
                    else:
                        await db.transition_task(await _refresh_task(db, task_id), "RUNNING",
                                                 f"第{rnd}轮返工完成，重新进入审查",
                                                 extra_set={"rework_count": rnd}, expect=_expect())
                    continue

                # ---- 本轮审查 ----
                # 每轮重读设置：长任务（多轮返工可达数十分钟）期间人工改的
                # 字数上限/通过分等必须在下一轮生效，不能用任务开始时的快照。
                settings = await db.get_settings()
                if not task.get("max_rework_explicit"):
                    # 非显式指定的返工上限中途重读设置，改设置下一轮生效
                    max_rework = int(settings.get("max_rework_rounds", 3))
                pass_score = float(settings.get("quality_pass_score", 85))
                wc_min = int(settings.get("word_count_min", 2000))
                wc_max = int(settings.get("word_count_max", 6000) or 0)
                # 严重超量先拆章再审查（拆完前半继续本轮；无法拆则留痕走返工）
                split_res = await maybe_split_chapter(
                    db, project, chapter_id, chapter_number, checkpoint, settings,
                    task_id, save_callback=save, fencing=_expect())
                if split_res.get("action") == "split":
                    await save()
                    ctx = await apply_score_guard(
                        await build_chapter_context(db, project_id, chapter_number))
                text = checkpoint["current_content"]
                title = checkpoint["current_title"]
                ver_no = int(checkpoint.get("current_version_number", 1))
                round_no = int(checkpoint.get("round", 0)) + 1
                fresh = await _refresh_task(db, task_id)
                if fresh.get("status") != "REVIEWING":
                    await db.transition_task(fresh, "REVIEWING", f"第{round_no}轮审查开始",
                                             expect=_expect())
                await save()

                # 三路审查并行：质量（LLM+确定性）/ 原创（候选比对+LLM）/ 合规（LLM+初筛提示）
                # 任一路异常不丢其他路结果：成功路先落库，再把错误抛给任务层如实记录。
                protected = _protected_terms(ctx)
                heur = checks.quality_heuristics(
                    text, word_count_min=wc_min, word_count_max=wc_max,
                    word_count_tolerance_ratio=float(
                        settings.get("word_count_tolerance_ratio") or 1.15),
                    protected_terms=protected,
                    protagonist_names=_protagonist_names(ctx),
                    include_reader_checks=True, title=title)
                prev_tail = ctx.get("previous_chapter_tail", "")
                dup_open = checks.check_duplicate_opening(
                    text, prev_tail,
                    prev_opening=ctx.get("previous_chapter_opening", ""))
                contradictions = checks.detect_contradictions(text, ctx)
                revision_det = checkpoint.pop("revision_det_issues", []) or []
                det_issues = heur["issues"] + dup_open + contradictions + revision_det
                for _di in det_issues:
                    _di.setdefault("evidence_verified", True)
                    _di.setdefault("source", "deterministic")
                current_hashes = shingle_hashes(text)
                own_docs, other_docs = await _originality_candidates(
                    db, project_id, chapter_number, current_hashes)
                internal_sim = checks.originality_similarity(text, own_docs, current_hashes)
                cross_sim = checks.originality_similarity(text, other_docs, current_hashes)
                # 局部相似：全章平均低也可能整段照抄；对候选章取正文算滑窗峰值
                # 与最长重合，命中记确定性 major（在原创路合并阻断）
                local_issues: list[dict] = []
                for _docs, _kind in ((own_docs, "项目内局部相似"),
                                     (other_docs, "跨项目局部相似")):
                    for _cand in sorted(_docs, key=lambda d: -(d.get("overlap_count") or 0))[:3]:
                        if not _cand.get("overlap_count"):
                            continue
                        _other = await db.col("chapters").find_one(
                            {"_id": _cand.get("chapter_id")}, {"content": 1})
                        if not _other or not _other.get("content"):
                            continue
                        _loc = checks.local_similarity(text, _other["content"])
                        if _loc["longest_run"] >= 120 or _loc["window_peak"] >= 0.8:
                            local_issues.append({
                                "type": _kind, "severity": "major",
                                "evidence": (f"与第{_cand.get('chapter_number')}章局部高度相似："
                                             f"最长连续重合 {_loc['longest_run']} 字，"
                                             f"滑窗峰值 {_loc['window_peak']}"),
                                "location": "局部段落", "evidence_verified": True,
                                "source": "deterministic",
                                "suggestion": "改写局部照抄/高度相似段落"})
                pre_hits = checks.compliance_prefilter(text)

                # 断点复用：本轮已落库的审查文档直接复用判定，不重调模型、不翻转结论
                _rev_id = _det_id("rev_", task_id, round_no, ver_no)
                _orig_id = _det_id("orig_", task_id, round_no, ver_no)
                _comp_id = _det_id("comp_", task_id, round_no, ver_no)
                _prev_rev, _prev_orig, _prev_comp = await asyncio.gather(
                    db.col("reviews").find_one({"_id": _rev_id}),
                    db.col("originality_checks").find_one({"_id": _orig_id}),
                    db.col("compliance_checks").find_one({"_id": _comp_id}))
                _leg_timeout = max(60, int(settings.get("task_timeout_seconds") or 3600) * 4 // 5)

                async def _leg(coro):
                    return await asyncio.wait_for(coro, timeout=_leg_timeout)

                async def _q():
                    if _prev_rev and _prev_rev.get("source") == "llm+deterministic":
                        return {"scores": _prev_rev.get("scores", {}),
                                "llm_total": _prev_rev.get("total", 0),
                                "issues": [], "summary": _prev_rev.get("summary", ""),
                                "llm": _prev_rev.get("model") or {}, "_reused": True,
                                "model_attribution": _prev_rev.get("model_attribution"),
                                "_prev_issues": _prev_rev.get("issues", [])}
                    return await _leg(quality_review_agent(
                        db, ctx, text, title, task_id=task_id, round_no=round_no,
                        version_number=ver_no))

                async def _o():
                    if _prev_orig and _prev_orig.get("source") != "deterministic_only":
                        return {"issues": [], "risk_level": _prev_orig.get("risk_level", "低"),
                                "similarities": _prev_orig.get("similarities", []),
                                "summary": _prev_orig.get("summary", ""), "_reused": True,
                                "model_attribution": _prev_orig.get("model_attribution"),
                                "_prev_issues": _prev_orig.get("issues", []),
                                "_prev_passed": _prev_orig.get("passed")}
                    return await _leg(originality_review_agent(
                        db, ctx, text, task_id=task_id, round_no=round_no,
                        version_number=ver_no,
                        compare_docs=internal_sim["top"] + cross_sim["top"]))

                async def _c():
                    if _prev_comp and _prev_comp.get("source") != "deterministic_only":
                        return {"passed": _prev_comp.get("passed"), "violations": [],
                                "risk_level": _prev_comp.get("risk_level", "低"),
                                "summary": _prev_comp.get("summary", ""), "_reused": True,
                                "model_attribution": _prev_comp.get("model_attribution"),
                                "_prev_violations": _prev_comp.get("violations", [])}
                    return await _leg(compliance_review_agent(
                        db, ctx, text, task_id=task_id, round_no=round_no,
                        version_number=ver_no, prefilter_hits=pre_hits))

                q_res, o_res, c_res = await asyncio.gather(_q(), _o(), _c(),
                                                           return_exceptions=True)
                leg_errors = []
                review_doc = orig_doc = comp_doc = None
                q = o = c = None
                issues = o_issues = violations = []
                q_passed = o_passed = c_passed = False
                hard_fail = False

                if isinstance(q_res, Exception):
                    leg_errors.append(f"质量审查失败：{q_res}")
                else:
                    q = q_res
                    if q.get("_reused"):
                        # 复用 LLM 结论但合并 fresh 确定性问题，丢弃旧确定性问题
                        _prev_det = (_prev_rev or {}).get("deterministic_issues") or []
                        _prev_llm = [i for i in (q.get("_prev_issues") or [])
                                     if i not in _prev_det]
                        issues = checks.merge_issues(
                            det_issues, checks.verify_evidence(_prev_llm, text))
                    else:
                        issues = checks.merge_issues(
                            det_issues, checks.verify_evidence(q["issues"], text))
                    # 通过规则收敛（见 evaluate_quality）：总分达标 + 无 critical/
                    # 确定性硬伤/单维度极低；LLM major 达标时降为建议但留痕。
                    q_eval = evaluate_quality(
                        scores=q["scores"], total=q["llm_total"], pass_score=pass_score,
                        issues=issues, det_issues=det_issues,
                        dimension_floor=float(settings["quality_dimension_floor"]
                                              if settings.get("quality_dimension_floor") is not None else 50))
                    hard_fail = q_eval["hard_rule_failed"]
                    q_passed = q_eval["passed"]
                    if q_passed:
                        # 达标无 critical：LLM major 降 minor 留痕，不阻断
                        issues = downgrade_passed_majors(issues, det_issues)
                    review_doc = {
                        "_id": _det_id("rev_", task_id, round_no, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "task_id": task_id, "version_number": ver_no,
                        "round": round_no, "source": "llm+deterministic", "scores": q["scores"],
                        "total": q["llm_total"], "passed": q_passed,
                        "issues": issues, "deterministic_issues": det_issues,
                        "hard_rule_failed": hard_fail, "summary": q["summary"],
                        "coverage": q.get("coverage") or (_prev_rev or {}).get("coverage"),
                        "dimension_floor": q_eval["dimension_floor"],
                        "low_dimensions": q_eval["low_dimensions"],
                        "downgraded_major_count": sum(
                            1 for i in issues if i.get("downgraded")),
                        "continuity_major_count": q_eval["continuity_major_count"],
                        "continuity_fail": q_eval["continuity_fail"],
                        "model": {"model_config_id": q["llm"].get("model_config_id"),
                                  "model_name": q["llm"].get("model_name"),
                                  "call_id": q["llm"].get("call_id")},
                        "model_attribution": q.get("model_attribution"),
                        "created_at": now(),
                    }
                    await _upsert_preserve(db, "reviews", review_doc)

                if isinstance(o_res, Exception):
                    leg_errors.append(f"原创性审查失败：{o_res}")
                else:
                    o = o_res
                    if o.get("_reused"):
                        _det_types = ("项目内重复", "项目内章节相似", "跨项目相似",
                                      "项目内局部相似", "跨项目局部相似")
                        o_issues = checks.verify_evidence(
                            [i for i in (o.get("_prev_issues") or [])
                             if i.get("type") not in _det_types], text)
                    else:
                        o_issues = checks.verify_evidence(list(o["issues"]), text)
                    o_issues.extend(local_issues)
                    for d in heur["duplicate_paragraphs"]:
                        o_issues.append({"type": "项目内重复", "severity": "major", "evidence": d["evidence"],
                                         "evidence_verified": True, "source": "deterministic",
                                         "suggestion": "删除或改写重复段落"})
                    for s_ in internal_sim["top"][:2]:
                        if s_["score"] >= float(settings.get("originality_internal_threshold", 0.55)):
                            o_issues.append({"type": "项目内章节相似", "severity": "major",
                                             "evidence": f"与第{s_['chapter_number']}章《{s_['title']}》8-gram 重合度 {s_['score']}",
                                             "suggestion": "改写高度相似片段"})
                    for s_ in cross_sim["top"][:2]:
                        if s_["score"] >= float(settings.get("originality_cross_threshold", 0.55)):
                            o_issues.append({"type": "跨项目相似", "severity": "major",
                                             "evidence": f"与其他项目章节 8-gram 重合度 {s_['score']}",
                                             "suggestion": "核实是否为过度借鉴并改写"})
                    # 原创性硬性否决（见 evaluate_originality）：高风险/critical/
                    # 确定性重复·相似才阻断，LLM 普通 major 不无限阻断。
                    o_passed = evaluate_originality(
                        risk_level=o.get("risk_level", "低"), issues=o_issues,
                        internal_max_score=internal_sim["max_score"],
                        cross_max_score=cross_sim["max_score"],
                        internal_threshold=float(settings.get("originality_internal_threshold", 0.55)),
                        cross_threshold=float(settings.get("originality_cross_threshold", 0.55)))["passed"]
                    orig_doc = {
                        "_id": _det_id("orig_", task_id, round_no, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "task_id": task_id, "version_number": ver_no,
                        "round": round_no, "internal_similarity": internal_sim, "cross_similarity": cross_sim,
                        "duplicate_paragraphs": heur["duplicate_paragraphs"], "risk_level": o.get("risk_level", "低"),
                        "issues": o_issues, "similarities": o.get("similarities", []), "passed": o_passed,
                        "coverage": o.get("coverage") or (_prev_orig or {}).get("coverage"),
                        "notes": "本检测基于 8-gram 片段重合与模型审查，仅用于风险提示，不构成绝对原创证明。",
                        "summary": o.get("summary", ""), "created_at": now(),
                        "model_attribution": o.get("model_attribution"),
                    }
                    await _upsert_preserve(db, "originality_checks", orig_doc)

                if isinstance(c_res, Exception):
                    leg_errors.append(f"合规审查失败：{c_res}")
                else:
                    c = c_res
                    # 初筛命中只是 minor 提示，不单独触发隔离；以合规 Agent 判定为准。
                    # 复用时合并 fresh 初筛、丢弃旧初筛；风险高强制不通过。
                    if c.get("_reused"):
                        _prev_hits = (_prev_comp or {}).get("prefilter_hits") or []
                        _prev_v = [v for v in (c.get("_prev_violations") or [])
                                   if v not in _prev_hits]
                        violations = checks.merge_issues(
                            checks.verify_evidence(_prev_v, text), pre_hits)
                    else:
                        violations = checks.merge_issues(
                            checks.verify_evidence(c["violations"], text), pre_hits)
                    # 有证据的 major/critical 违规才硬阻断；evidence 验真失败的
                    # 只留痕（模型 passed=false/风险高仍一票否决）
                    c_hard = (not c["passed"]) or normalize_risk(c.get("risk_level")) == "高" or any(
                        v.get("severity") in ("critical", "major")
                        and v.get("evidence_verified") is not False
                        for v in violations if v not in pre_hits)
                    c_passed = not c_hard
                    comp_doc = {
                        "_id": _det_id("comp_", task_id, round_no, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "task_id": task_id, "version_number": ver_no,
                        "round": round_no, "passed": c_passed, "risk_level": c.get("risk_level", "低"),
                        "violations": violations, "prefilter_hits": pre_hits, "summary": c.get("summary", ""),
                        "coverage": c.get("coverage") or (_prev_comp or {}).get("coverage"),
                        "resolution": None, "created_at": now(),
                        "model_attribution": c.get("model_attribution"),
                    }
                    await _upsert_preserve(db, "compliance_checks", comp_doc,
                                           preserve=("resolution",))

                chapter_review_set = {
                    "review_ids": [r["_id"] async for r in db.col("reviews").find(
                        {"chapter_id": chapter_id}).sort("created_at", 1)],
                    "updated_at": now()}
                if orig_doc:
                    chapter_review_set["originality_check_id"] = orig_doc["_id"]
                if comp_doc:
                    chapter_review_set["compliance_check_id"] = comp_doc["_id"]
                await db.col("chapters").update_one(
                    {"_id": chapter_id, "status": {"$nin": ARCHIVED_STATUSES}},
                    {"$set": chapter_review_set})

                if leg_errors:
                    # 确定性结果不丢：失败路也落库（标注 deterministic_only，重跑会重调该路）
                    if isinstance(q_res, Exception):
                        await _upsert_preserve(db, "reviews", {
                            "_id": _rev_id, "project_id": project_id, "chapter_id": chapter_id,
                            "chapter_number": chapter_number, "task_id": task_id,
                            "version_number": ver_no, "round": round_no,
                            "source": "deterministic_only", "scores": {}, "total": 0,
                            "passed": False, "issues": det_issues,
                            "deterministic_issues": det_issues,
                            "hard_rule_failed": any(i.get("severity") in ("critical", "major")
                                                    for i in det_issues),
                            "summary": f"质量审查模型失败：{q_res}", "model": {},
                            "created_at": now()})
                    if isinstance(o_res, Exception):
                        await _upsert_preserve(db, "originality_checks", {
                            "_id": _orig_id, "project_id": project_id, "chapter_id": chapter_id,
                            "chapter_number": chapter_number, "task_id": task_id,
                            "version_number": ver_no, "round": round_no,
                            "source": "deterministic_only",
                            "internal_similarity": internal_sim, "cross_similarity": cross_sim,
                            "duplicate_paragraphs": heur["duplicate_paragraphs"],
                            "risk_level": "未知", "issues": [], "similarities": [],
                            "passed": False, "summary": f"原创性审查模型失败：{o_res}",
                            "created_at": now()})
                    if isinstance(c_res, Exception):
                        await _upsert_preserve(db, "compliance_checks", {
                            "_id": _comp_id, "project_id": project_id, "chapter_id": chapter_id,
                            "chapter_number": chapter_number, "task_id": task_id,
                            "version_number": ver_no, "round": round_no,
                            "source": "deterministic_only", "passed": False,
                            "risk_level": "未知", "violations": pre_hits,
                            "prefilter_hits": pre_hits,
                            "summary": f"合规审查模型失败：{c_res}",
                            "resolution": None, "created_at": now()},
                            preserve=("resolution",))
                    # 失败路重试时 round 递增，确定性审查 ID 随之更新，
                    # 不与本轮 deterministic_only 记录互相覆盖
                    checkpoint["round"] = round_no
                    await save()
                    raise LLMError("；".join(leg_errors))

                checkpoint["round"] = round_no

                # 记录本轮候选（返工上限自动选优用）：critical 数含三路
                _crit_count = sum(
                    1 for i in issues + o_issues + violations
                    if i.get("severity") == "critical"
                    and i.get("evidence_verified") is not False)
                _cands = [x for x in checkpoint.get("review_candidates", [])
                          if x.get("version_number") != ver_no]
                _cands.append({
                    "version_number": ver_no, "version_id": checkpoint.get("current_version_id"),
                    "title": title, "total": q["llm_total"], "scores": q["scores"],
                    "critical_count": _crit_count,
                    "continuity_major_count": q_eval["continuity_major_count"],
                    "compliance_passed": c_passed, "quality_passed": q_passed,
                    "originality_passed": o_passed,
                    "review_id": review_doc["_id"], "originality_id": orig_doc["_id"],
                    "compliance_id": comp_doc["_id"],
                    "issues": issues, "originality_issues": o_issues,
                    "violations": violations, "round": round_no})
                checkpoint["review_candidates"] = _cands

                # 低分达标自动润色复审：只有三路全过且分数严格高于原稿才采用润色稿，
                # 否则回退原稿继续归档（原稿已达标，不因润色变差而返工/降级）。
                _polish_review = bool(checkpoint.pop("soft_polish_review", False))
                _polish_revert = None
                if _polish_review:
                    _base_ver = int(checkpoint.get("soft_polish_base_version") or 0)
                    _base = next((c for c in _cands
                                  if c.get("version_number") == _base_ver), None)
                    _base_total = float((_base or {}).get("total") or 0)
                    _cur_total = float(q.get("llm_total") or 0)
                    _base_read = float((_base or {}).get("scores", {}).get("readability") or 0) \
                        if _base else 0
                    _cur_read = float((q.get("scores") or {}).get("readability") or 0)
                    _guard_blocks_polish = bool(checkpoint.get("score_guard")) \
                        and _base_read and _cur_read < _base_read
                    if (q_passed and o_passed and c_passed and _base is not None
                            and _cur_total > _base_total
                            and not _guard_blocks_polish):
                        checkpoint["soft_polish_result"] = {
                            "adopted": True, "base_version": _base_ver,
                            "base_total": _base_total, "chosen_version": ver_no,
                            "chosen_total": _cur_total}
                        await db.log(
                            "polish",
                            f"第{chapter_number}章低分达标自动润色生效："
                            f"v{_base_ver}（{_base_total} 分）→ v{ver_no}（{_cur_total} 分）",
                            project_id=project_id, task_id=task_id)
                    elif _base is not None:
                        _polish_revert = _base
                    else:
                        checkpoint["soft_polish_result"] = {
                            "adopted": bool(q_passed and o_passed and c_passed),
                            "base_version": _base_ver, "chosen_version": ver_no,
                            "chosen_total": _cur_total,
                            "note": "未找到原稿候选，按当前稿处理"}

                auto_selected = None
                if _polish_revert is not None:
                    best = _polish_revert
                    _bver = await db.col("chapter_versions").find_one(
                        {"chapter_id": chapter_id,
                         "version_number": best["version_number"]})
                    if _bver:
                        text = _bver.get("content") or text
                        title = _bver.get("title") or title
                        checkpoint["current_version_id"] = _bver["_id"]
                    ver_no = int(best["version_number"])
                    title = best.get("title") or title
                    issues = best.get("issues") or issues
                    o_issues = best.get("originality_issues") or o_issues
                    violations = best.get("violations") or violations
                    review_doc = {"_id": best["review_id"]}
                    orig_doc = {"_id": best["originality_id"]}
                    comp_doc = {"_id": best["compliance_id"]}
                    q = {**q, "scores": best.get("scores") or q["scores"],
                         "llm_total": best.get("total")}
                    checkpoint["current_content"] = text
                    checkpoint["current_title"] = title
                    checkpoint["current_version_number"] = ver_no
                    checkpoint["soft_polish_result"] = {
                        "adopted": False, "base_version": best["version_number"],
                        "base_total": best.get("total"),
                        "chosen_version": ver_no, "chosen_total": best.get("total"),
                        "reason": "润色稿未通过或分数未提高，保留原稿"}
                    _pr = await db.col("chapters").update_one(
                        {"_id": chapter_id,
                         "status": {"$nin": ARCHIVED_STATUSES}},
                        {"$set": {"title": title, "content": text,
                                  "current_version_id": checkpoint.get("current_version_id"),
                                  "version_count": ver_no, "updated_at": now()}})
                    if _pr.matched_count == 0:
                        raise LeaseLost("章节已被其他执行体定稿，旧执行体中止写回")
                    await db.log(
                        "polish",
                        f"第{chapter_number}章低分达标润色未超过原稿，"
                        f"保留原稿 v{ver_no}（{best.get('total')} 分）",
                        project_id=project_id, task_id=task_id)
                    q_passed = o_passed = c_passed = True
                elif not (q_passed and o_passed and c_passed):
                    rework_done = int(checkpoint.get("rework_count", 0))
                    if rework_done < max_rework:
                        # 含合规/critical/低分：返工期内针对问题返工，不隔离不停
                        checkpoint.update({"stage": "revising",
                                           "pending_issues": issues + o_issues + violations})
                        await save()
                        await transition("REVISING", f"第{round_no}轮审查未通过（质量分 {q['llm_total']}，硬性问题 {hard_fail}，原创性 {o_passed}，合规 {c_passed}），进入第{rework_done + 1}轮返工")
                        continue
                    # 返工上限耗尽：自动选优通过归档待发布，不停等人工
                    # （Qin 定版全程自动；合规风险醒目留痕见下）
                    best = select_best_candidate(
                        _cands, guard_aware=bool(checkpoint.get("score_guard")))
                    _bver = await db.col("chapter_versions").find_one(
                        {"chapter_id": chapter_id,
                         "version_number": best["version_number"]})
                    if _bver:
                        text = _bver.get("content") or text
                        title = _bver.get("title") or title
                        checkpoint["current_version_id"] = _bver["_id"]
                    ver_no = int(best["version_number"])
                    title = best.get("title") or title
                    issues = best.get("issues") or issues
                    o_issues = best.get("originality_issues") or o_issues
                    violations = best.get("violations") or violations
                    review_doc = {"_id": best["review_id"]}
                    orig_doc = {"_id": best["originality_id"]}
                    comp_doc = {"_id": best["compliance_id"]}
                    q = {**q, "scores": best.get("scores") or q["scores"],
                         "llm_total": best.get("total")}
                    _risk = []
                    if best.get("critical_count"):
                        _risk.append(f"含 {best['critical_count']} 条 critical 自动放行")
                    if best.get("continuity_major_count"):
                        _risk.append(
                            f"含 {best['continuity_major_count']} 条连续性 major 自动放行")
                    compliance_blocked = not best.get("compliance_passed")
                    if compliance_blocked:
                        _risk.append("合规未通过（平台红线）：阻断发布包，"
                                     "须改稿复审通过后才能发布")
                    if not best.get("quality_passed"):
                        _risk.append(f"质量分 {best.get('total')} 未达标自动放行")
                    if not best.get("originality_passed"):
                        _risk.append("原创性未通过自动放行")
                    auto_selected = {
                        "version_number": ver_no, "total": best.get("total"),
                        "critical_count": best.get("critical_count"),
                        "rework_rounds": rework_done, "risk_flags": _risk,
                        "compliance_blocked": compliance_blocked,
                        "reason": ("返工上限自动选优归档（合规阻断发布）"
                                   if compliance_blocked
                                   else "返工上限自动选优通过"),
                        "at": now()}
                    checkpoint["auto_selected"] = auto_selected
                    checkpoint["compliance_blocked"] = compliance_blocked
                    checkpoint["current_content"] = text
                    checkpoint["current_title"] = title
                    checkpoint["current_version_number"] = ver_no
                    # 合规永不自动放行：只给质量/原创记选优通过，
                    # 合规记录保持未通过，发布包复检据此硬阻断
                    for _col, _id in (("reviews", best["review_id"]),
                                      ("originality_checks", best["originality_id"])):
                        await db.col(_col).update_one(
                            {"_id": _id},
                            {"$set": {"auto_selected_pass": True,
                                      "auto_select_reason": "返工上限自动选优通过",
                                      "auto_select_risk_flags": _risk}})
                    _as = await db.col("chapters").update_one(
                        {"_id": chapter_id,
                         "status": {"$nin": ARCHIVED_STATUSES}},
                        {"$set": {"auto_selected": auto_selected,
                                  "compliance_blocked": compliance_blocked,
                                  "publish_risk_flags": _risk,
                                  "title": title, "content": text,
                                  "current_version_id": checkpoint.get("current_version_id"),
                                  "version_count": ver_no, "updated_at": now()}})
                    if _as.matched_count == 0:
                        raise LeaseLost("章节已被其他执行体定稿，旧执行体中止写回")
                    await db.log("auto_select",
                                 f"第{chapter_number}章返工 {rework_done} 轮未通过，"
                                 f"自动选优 v{ver_no}（{best.get('total')} 分）归档待发布"
                                 + (f"；风险：{'；'.join(_risk)}" if _risk else ""),
                                 project_id=project_id, task_id=task_id)
                    q_passed = o_passed = c_passed = True

                # 低分达标自动润色：85 分照样通过，但低于 88 分追加 1 轮润色再择优
                # （不提高通过线、不占返工轮次、不因润色失败降级原稿）。
                if (q_passed and o_passed and c_passed and auto_selected is None
                        and not checkpoint.get("soft_polish_used")
                        and float(q.get("llm_total") or 0) < QUALITY_POLISH_BELOW):
                    _pdims = sorted(
                        ((k, float(v)) for k, v in (q.get("scores") or {}).items()
                         if isinstance(v, (int, float)) and not isinstance(v, bool)),
                        key=lambda kv: kv[1])[:2]
                    _polish_issues = [i for i in (issues or []) if isinstance(i, dict)][:12]
                    _polish_issues.append({
                        "type": "润色提升", "severity": "minor",
                        "evidence": (f"本轮质量分 {q.get('llm_total')}，"
                                     f"低于自动润色线 {QUALITY_POLISH_BELOW:g}"),
                        "location": "全章",
                        "suggestion": ("在不改变剧情事实、人物设定、伏笔、时间线与章节结构的前提下"
                                       "做一轮润色：优化语言节奏与场景细节、增强阅读吸引力、"
                                       "落实上述审稿建议"
                                       + ("；优先提升低分维度："
                                          + "、".join(f"{k}({v:g})" for k, v in _pdims)
                                          if _pdims else "")),
                        "evidence_verified": True, "source": "soft_polish"})
                    checkpoint["soft_polish_used"] = True
                    checkpoint["soft_polish_pending"] = True
                    checkpoint["soft_polish_base_version"] = ver_no
                    checkpoint["soft_polish_base_total"] = q.get("llm_total")
                    checkpoint.update({"stage": "revising", "pending_issues": _polish_issues})
                    await save()
                    await transition(
                        "REVISING",
                        f"第{round_no}轮审查通过但质量 {q['llm_total']} 分低于 "
                        f"{QUALITY_POLISH_BELOW:g}，不阻断，自动追加 1 轮润色后择优")
                    continue

                if q_passed and o_passed and c_passed:
                    # 达标不带病归档：错别字先轻量校对修正（唯一定位才自动改，
                    # 生成新版本留痕；改不了的留痕提示人工），不整章返工、
                    # 不重跑三路审查，修正后进 memory 用的是修正稿。
                    typo_res = await apply_typo_correction(
                        db, chapter_id=chapter_id, project_id=project_id,
                        chapter_number=chapter_number, version_number=ver_no,
                        title=title, text=text, issues=issues, task_id=task_id,
                        settings=settings, det_issues=det_issues,
                        protected_terms=protected,
                        model_attribution=(review_doc or {}).get("model_attribution"))
                    if typo_res["applied"]:
                        checkpoint["current_content"] = typo_res["content"]
                        checkpoint["current_version_id"] = typo_res["version_id"]
                        checkpoint["current_version_number"] = typo_res["version_number"]
                        _hist = checkpoint.setdefault("version_history", [])
                        if typo_res["version_id"] not in _hist:
                            _hist.append(typo_res["version_id"])
                    checkpoint["typo_corrections"] = typo_res["applied"]
                    checkpoint["typo_unresolved"] = typo_res["unresolved"]
                    if typo_res["applied"] or typo_res["unresolved"]:
                        await db.col("reviews").update_one(
                            {"_id": review_doc["_id"]},
                            {"$set": {"typo_corrections": typo_res["applied"],
                                      "typo_unresolved": typo_res["unresolved"],
                                      "typo_correction_version": typo_res["version_number"]
                                      if typo_res["applied"] else None}})
                    checkpoint.update({"stage": "memory", "pending_issues": [],
                                       "quality_review_id": review_doc["_id"], "originality_check_id": orig_doc["_id"],
                                       "compliance_check_id": comp_doc["_id"], "last_scores": q["scores"],
                                       "last_total": q["llm_total"]})
                    await save()
                    _typo_note = (f"，自动校对修正 {len(typo_res['applied'])} 处错别字"
                                  if typo_res["applied"] else "")
                    if auto_selected:
                        await transition("APPROVED", f"返工上限自动选优通过：选 v{auto_selected['version_number']}（质量 {auto_selected['total']} 分）归档待发布"
                                         + (f"；风险留痕：{'；'.join(auto_selected['risk_flags'])}" if auto_selected["risk_flags"] else "")
                                         + _typo_note)
                    else:
                        await transition("APPROVED", f"第{round_no}轮审查通过（质量 {q['llm_total']} 分，原创性低风险，合规通过{_typo_note}）")
                    break  # 跳出审查循环 -> memory 阶段


            # ---------- 5. 记忆更新 ----------
            if checkpoint.get("stage") == "memory":
                await check_point()
                text = checkpoint["current_content"]
                title = checkpoint["current_title"]
                ver_no = int(checkpoint.get("current_version_number", 1))
                # 幂等：同一章节同一正文版本已有记忆文档则复用（不重复调模型、不重复落库）；
                # 后续人物/伏笔/事件更新各自带幂等标记，中途崩溃重入可安全补齐。
                mem_doc = await db.col("story_memories").find_one(
                    {"project_id": project_id, "chapter_number": chapter_number,
                     "source_version": ver_no}, sort=[("version", -1)])
                if mem_doc:
                    mem = {"summary": mem_doc.get("summary", ""), "facts": mem_doc.get("facts", []),
                           "characters_appearing": mem_doc.get("characters_appearing", []),
                           "events": mem_doc.get("events", []),
                           "character_changes": mem_doc.get("character_changes", []),
                           "timeline": mem_doc.get("timeline", []),
                           "foreshadow_changes": mem_doc.get("foreshadow_changes", []),
                           "new_characters": mem_doc.get("new_characters", []),
                           "unresolved_conflicts": mem_doc.get("unresolved_conflicts", [])}
                    mem_version = int(mem_doc.get("version", 1))
                else:
                    mem = await memory_agent(db, ctx, text, title, task_id=task_id)
                    latest_mem = await db.col("story_memories").find_one(
                        {"project_id": project_id, "chapter_number": chapter_number},
                        sort=[("version", -1)])
                    mem_version = int(latest_mem.get("version", 0)) + 1 if latest_mem else 1
                    mem_doc = {
                        "_id": _det_id("mem_", project_id, chapter_number, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "version": mem_version,
                        "source_chapter": chapter_number,
                        "source_version": ver_no, "task_id": task_id, "summary": mem.get("summary", ""),
                        "facts": mem.get("facts", []), "characters_appearing": mem.get("characters_appearing", []),
                        "events": mem.get("events", []), "character_changes": mem.get("character_changes", []),
                        "timeline": mem.get("timeline", []), "foreshadow_changes": mem.get("foreshadow_changes", []),
                        "new_characters": mem.get("new_characters", []),
                        "unresolved_conflicts": mem.get("unresolved_conflicts", []),
                        "coverage": mem.get("coverage"), "created_at": now(),
                        "model_attribution": mem.get("_model_attribution"),
                    }
                    try:
                        await db.col("story_memories").insert_one(mem_doc)
                    except DuplicateKeyError:
                        # 并发胜方文档为准，后续应用也用胜方内容，保持一致
                        mem_doc = await db.col("story_memories").find_one({"_id": mem_doc["_id"]}) or mem_doc
                        mem_version = int(mem_doc.get("version", mem_version))
                        mem = {"summary": mem_doc.get("summary", ""), "facts": mem_doc.get("facts", []),
                               "characters_appearing": mem_doc.get("characters_appearing", []),
                               "events": mem_doc.get("events", []),
                               "character_changes": mem_doc.get("character_changes", []),
                               "timeline": mem_doc.get("timeline", []),
                               "foreshadow_changes": mem_doc.get("foreshadow_changes", []),
                               "new_characters": mem_doc.get("new_characters", []),
                               "unresolved_conflicts": mem_doc.get("unresolved_conflicts", [])}

                # 更新人物当前状态（后续章节上下文读取最新状态）；同一人物在单章内多次变化只递增一次版本
                changes_by_char: dict[str, list[dict]] = {}
                for ch in mem.get("character_changes", []) or []:
                    name = ch.get("character")
                    field = ch.get("field")
                    if not name or not field:
                        continue
                    changes_by_char.setdefault(name, []).append(ch)
                # 记忆新人物自动建档：new_characters + 出场/变化中未建档者
                _known = {c.get("name") async for c in db.col("characters").find(
                    {"project_id": project_id}, {"name": 1})}
                _new_specs: dict[str, dict] = {}
                for spec in mem.get("new_characters", []) or []:
                    if isinstance(spec, dict) and spec.get("name"):
                        _new_specs[str(spec["name"]).strip()] = spec
                for _nm in list(mem.get("characters_appearing", []) or []) + list(changes_by_char):
                    _nm = str(_nm).strip()
                    if _nm and _nm not in _known and _nm not in _new_specs \
                            and len(_nm) <= 30:
                        _new_specs[_nm] = {"name": _nm}
                for _nm, spec in _new_specs.items():
                    if _nm in _known:
                        continue
                    try:
                        await db.col("characters").insert_one({
                            "_id": _det_id("char_", project_id, _nm),
                            "project_id": project_id, "name": _nm,
                            "role": spec.get("role") or "配角", "gender": "",
                            "age": "", "identity": spec.get("identity", ""),
                            "appearance": "", "personality": spec.get("personality", ""),
                            "motivation": spec.get("motivation", ""),
                            "speech_style": "", "abilities": "", "flaws": "",
                            "growth_arc": "", "importance": 3,
                            "current_state": {"location": "", "condition": "正常",
                                              "goal": "", "knowledge": [],
                                              "summary": f"第{chapter_number}章新出场，自动建档"},
                            "first_chapter": chapter_number,
                            "last_updated_chapter": chapter_number, "version": 1,
                            "auto_created": True,
                            "created_at": now(), "updated_at": now()})
                        _known.add(_nm)
                    except DuplicateKeyError:
                        _known.add(_nm)  # 并发已建档
                for name, changes in changes_by_char.items():
                    for _attempt in range(3):
                        char = await db.col("characters").find_one(
                            {"project_id": project_id, "name": name})
                        if not char:
                            break
                        if mem_doc["_id"] in (char.get("applied_memory_ids") or []):
                            break  # 已应用，不重复递增版本
                        st = dict(char.get("current_state") or {})
                        import re as _re_mem
                        for ch in changes:
                            field = ch.get("field")
                            to = str(ch.get("to", "") or "")
                            if field in ("location", "goal"):
                                st[field] = to
                                st["summary"] = f"第{chapter_number}章：{field} -> {to}"
                            elif field == "condition":
                                # condition 多值拆分；伤势单独存 injury 不覆盖主状态；
                                # 死亡为终态不被较轻状态覆盖
                                parts = [x.strip() for x in _re_mem.split(
                                    r"[；;、，,]", to) if x.strip()]
                                conditions = list(st.get("conditions") or [])
                                for part in parts:
                                    if _re_mem.search(r"伤|骨折|中毒|失血", part) \
                                            and not _re_mem.search(r"死亡|已死", part):
                                        _inj = str(st.get("injury") or "")
                                        if part not in _inj:
                                            st["injury"] = f"{_inj}；{part}" if _inj else part
                                    elif part not in conditions:
                                        conditions.append(part)
                                cur = str(st.get("condition") or "")
                                if _re_mem.search(r"死亡|已死|阵亡|身亡", cur) \
                                        and not _re_mem.search(r"死亡|已死|复活", to):
                                    pass  # 死亡不被覆盖
                                elif parts:
                                    main = [x for x in parts
                                            if not _re_mem.search(r"伤|骨折|中毒|失血", x)]
                                    if main:
                                        st["condition"] = main[0]
                                    elif cur in ("", "正常"):
                                        # 只有伤势时主状态即伤势（如重伤），
                                        # injury 字段同时保留不互相覆盖
                                        st["condition"] = parts[0]
                                st["conditions"] = conditions
                                st["summary"] = f"第{chapter_number}章：condition -> {to}"
                            elif field == "injury":
                                _inj = str(st.get("injury") or "")
                                if to and to not in _inj:
                                    st["injury"] = f"{_inj}；{to}" if _inj else to
                                st["summary"] = f"第{chapter_number}章：伤势 -> {to}"
                            elif field == "ability":
                                abilities = list(st.get("ability_list") or [])
                                if to and to not in abilities:
                                    abilities.append(to)
                                st["ability_list"] = abilities
                                st["abilities"] = "；".join(abilities)
                                st["summary"] = f"第{chapter_number}章：能力 -> {to}"
                            elif field == "inventory":
                                inv = list(st.get("inventory") or [])
                                lost = _re_mem.match(r"^(?:失去|丢失|交出|消耗)[:：]?\s*(.+)$", to)
                                if lost:
                                    inv = [x for x in inv if lost.group(1) not in str(x)]
                                elif to and to not in inv:
                                    inv.append(to)
                                st["inventory"] = inv
                                st["summary"] = f"第{chapter_number}章：物品 -> {to}"
                            elif field in ("age", "identity"):
                                st[field] = to
                                st["summary"] = f"第{chapter_number}章：{field} -> {to}"
                            elif field == "knowledge":
                                kn = list(st.get("knowledge") or [])
                                if to and to not in kn:
                                    kn.append(to)
                                st["knowledge"] = kn
                            elif field == "relation":
                                st["summary"] = f"第{chapter_number}章：关系变化 -> {to}"
                        # CAS：version 未被并发/人工修改才写，冲突则重读合并
                        res = await db.col("characters").update_one(
                            {"_id": char["_id"], "version": char.get("version", 1),
                             "applied_memory_ids": {"$ne": mem_doc["_id"]}},
                            {"$set": {"current_state": st,
                                      "last_updated_chapter": max(
                                          chapter_number,
                                          int(char.get("last_updated_chapter") or 0)),
                                      "version": int(char.get("version", 1)) + 1,
                                      "updated_at": now()},
                             "$addToSet": {"applied_memory_ids": mem_doc["_id"]}})
                        if res.matched_count:
                            break

                # 更新伏笔
                for _fci, fc in enumerate(mem.get("foreshadow_changes", []) or []):
                    ftitle = fc.get("title")
                    action = fc.get("action")
                    if not ftitle:
                        continue
                    fs = await db.col("foreshadows").find_one({"project_id": project_id, "title": ftitle})
                    if fs is None:
                        # 模糊匹配：标题近似（包含/相似度>=0.75）视为同一伏笔，
                        # 防模型改写标题导致伏笔重复建档、旧伏笔永不回收
                        import difflib as _dl
                        _norm = lambda x: "".join(str(x or "").split())  # noqa: E731
                        _best, _best_score = None, 0.0
                        async for _cand in db.col("foreshadows").find(
                                {"project_id": project_id, "status": {"$ne": "resolved"}}):
                            _a, _b = _norm(ftitle), _norm(_cand.get("title"))
                            if not _a or not _b:
                                continue
                            _score = 1.0 if (_a in _b or _b in _a) else \
                                _dl.SequenceMatcher(None, _a, _b).ratio()
                            if _score > _best_score:
                                _best, _best_score = _cand, _score
                        if _best is not None and _best_score >= 0.75:
                            fs = _best
                    hist_entry = {"chapter": chapter_number, "action": action,
                                  "note": fc.get("description", ""), "memory_id": mem_doc["_id"],
                                  "apply_key": f"{mem_doc['_id']}|{_fci}"}
                    if fs is None:
                        status = "resolved" if action == "resolve" else ("in_progress" if action == "advance" else "open")
                        try:
                            await db.col("foreshadows").insert_one({
                                "_id": _det_id("fs_", project_id, ftitle),
                                "project_id": project_id, "title": ftitle,
                                "description": fc.get("description", ""), "planted_chapter": chapter_number,
                                "planned_payoff_chapter": None, "status": status,
                                "latest_update": fc.get("description", ""),
                                "resolved_chapter": chapter_number if action == "resolve" else None,
                                "history": [hist_entry],
                                "created_at": now(), "updated_at": now()})
                        except DuplicateKeyError:
                            fs = (await db.col("foreshadows").find_one(
                                {"project_id": project_id, "title": ftitle})
                                or await db.col("foreshadows").find_one(
                                    {"_id": _det_id("fs_", project_id, ftitle)}))
                    if fs is not None:
                        if any(h.get("apply_key") == hist_entry["apply_key"]
                               for h in (fs.get("history") or [])):
                            continue
                        status = fs.get("status", "open")
                        update = {"latest_update": fc.get("description", ""), "updated_at": now()}
                        if action == "resolve":
                            status = "resolved"
                            update["resolved_chapter"] = chapter_number
                        elif action == "advance" and status == "open":
                            status = "in_progress"
                        update["status"] = status
                        # 原子 $push + apply_key 守卫，防并发整数组覆盖/重复追加
                        await db.col("foreshadows").update_one(
                            {"_id": fs["_id"], "history.apply_key": {"$ne": hist_entry["apply_key"]}},
                            {"$set": update, "$push": {"history": hist_entry}})

                # 记录剧情事件（确定性 ID + upsert，重入不重复）
                for _ei, ev in enumerate(mem.get("events", []) or []):
                    evt_id = _det_id("evt_", mem_doc["_id"], _ei, ev.get("event", ""))
                    await db.col("story_events").update_one(
                        {"_id": evt_id},
                        {"$setOnInsert": {
                            "_id": evt_id, "project_id": project_id, "chapter_id": chapter_id,
                            "chapter_number": chapter_number, "event": ev.get("event", ""),
                            "event_type": ev.get("event_type", "主线"),
                            "characters": ev.get("characters", []), "created_at": now()}},
                        upsert=True)

                # 更新剧情进度与未解决冲突
                target_chapters = int(project.get("target_chapters") or 200)
                progress = min(100.0, round(chapter_number / max(1, target_chapters) * 100, 1))
                await db.col("plot_arcs").update_many(
                    {"project_id": project_id, "arc_type": "main"},
                    [{"$set": {"progress": {"$max": [{"$ifNull": ["$progress", 0]}, progress]},
                               "updated_at": now()}}])
                await db.col("chapter_plans").update_one({"project_id": project_id, "chapter_number": chapter_number},
                                                         {"$set": {"status": "done", "updated_at": now()}})
                # 旧章重入不覆盖新章的 unresolved_conflicts
                await db.col("story_bibles").update_one(
                    {"project_id": project_id,
                     "$or": [{"last_memory_chapter": {"$exists": False}},
                             {"last_memory_chapter": {"$lte": chapter_number}}]},
                    {"$addToSet": {"facts": {"$each": mem.get("facts", []) or []}},
                     "$set": {"unresolved_conflicts": mem.get("unresolved_conflicts", []) or [],
                              "last_memory_chapter": chapter_number, "updated_at": now()}})
                await db.col("story_bibles").update_one(
                    {"project_id": project_id},
                    {"$addToSet": {"facts": {"$each": mem.get("facts", []) or []}}})
                # 带章号事实记录：上下文按章截断读回，防未来事实泄漏
                _fact_recs = [{"fact": str(f), "chapter": chapter_number}
                              for f in mem.get("facts", []) or [] if str(f).strip()]
                if _fact_recs:
                    await db.col("story_bibles").update_one(
                        {"project_id": project_id},
                        {"$addToSet": {"fact_records": {"$each": _fact_recs}}})

                checkpoint.update({"stage": "archive", "memory_id": mem_doc["_id"],
                                   "memory_version": mem_version, "memory": {
                    "summary": mem.get("summary", ""), "characters": mem.get("characters_appearing", []),
                    "events": mem.get("events", []), "character_changes": mem.get("character_changes", []),
                    "timeline": mem.get("timeline", []), "foreshadow_changes": mem.get("foreshadow_changes", [])}})
                await save()

            # ---------- 6. 定稿归档 ----------
            if checkpoint.get("stage") == "archive":
                await check_point()
                text = checkpoint["current_content"]
                title = checkpoint["current_title"]
                ver_no = int(checkpoint.get("current_version_number", 1))
                mem = checkpoint.get("memory", {})
                mem_version = int(checkpoint.get("memory_version") or 1)
                archive_path = _archive_markdown(config.ARCHIVE_DIR, project, chapter_number, ver_no, title, text)
                checkpoint["archive_path"] = archive_path
                await db.col("chapter_versions").update_one(
                    {"_id": checkpoint["current_version_id"]},
                    {"$set": {"is_final": True, "final_at": now()}})
                # 校对修正版本保留 source=typo_correction 来源，不被 final 覆盖
                await db.col("chapter_versions").update_one(
                    {"_id": checkpoint["current_version_id"],
                     "source": {"$ne": "typo_correction"}},
                    {"$set": {"source": "final"}})
                _arch = await db.col("chapters").update_one(
                    {"_id": chapter_id,
                     "status": {"$nin": ["PUBLISHED", "PUBLISH_PENDING"]}}, {"$set": {
                    "title": title, "content": text, "summary": mem.get("summary", ""),
                    "word_count": count_cjk_words(text), "status": "ARCHIVED",
                    "current_version_id": checkpoint["current_version_id"], "version_count": ver_no,
                    "characters": mem.get("characters", []), "events": mem.get("events", []),
                    "character_changes": mem.get("character_changes", []),
                    "timeline_changes": mem.get("timeline", []),
                    "foreshadow_changes": mem.get("foreshadow_changes", []),
                    "review_ids": [r["_id"] async for r in db.col("reviews").find({"chapter_id": chapter_id}).sort("created_at", 1)],
                    "model_records": [r async for r in db.col("agent_runs").find({"task_id": task_id}, {
                        "agent": 1, "model_name": 1, "model_config_id": 1, "call_id": 1, "cost": 1,
                        "model_attribution": 1, "created_at": 1})],
                    "originality_check_id": checkpoint.get("originality_check_id"),
                    "compliance_check_id": checkpoint.get("compliance_check_id"),
                    # 归档时预计算原创性 8-gram 哈希，后续审查按索引取候选
                    "shingle_hashes": shingle_hashes(text), "shingle_backfilled": True,
                    "archive_path": archive_path, "archived_at": now(), "publish_status": "not_ready",
                    "stats": {"total_score": checkpoint.get("last_total"), "scores": checkpoint.get("last_scores"),
                              "rework_count": checkpoint.get("rework_count", 0), "rounds": checkpoint.get("round", 0)},
                    "updated_at": now()}})
                if _arch.matched_count == 0:
                    _cur = await db.col("chapters").find_one(
                        {"_id": chapter_id}, {"status": 1, "current_version_id": 1})
                    if not _cur or _cur.get("current_version_id") != checkpoint.get("current_version_id"):
                        raise LeaseLost("章节已被其他执行体定稿，旧执行体中止归档写回")
                checkpoint["stage"] = "publish_prep"
                await save()
                await transition("ARCHIVED", f"定稿归档（v{ver_no}），记忆已更新（v{mem_version}）")

            # ---------- 7. 发布准备队列 ----------
            if checkpoint.get("stage") == "publish_prep":
                await check_point()
                if checkpoint.get("compliance_blocked"):
                    # 合规红线：归档保留但不进发布队列、不生成发布包；
                    # 续写链不断（下一章照常生产），本章改稿复审后解除
                    await db.col("chapters").update_one(
                        {"_id": chapter_id},
                        {"$set": {"status": "ARCHIVED",
                                  "publish_status": "blocked_compliance",
                                  "compliance_blocked": True,
                                  "updated_at": now()}})
                    checkpoint["stage"] = "done"
                    result = {"chapter_id": chapter_id,
                              "chapter_number": chapter_number,
                              "compliance_blocked": True,
                              "versions": checkpoint.get(
                                  "current_version_number"),
                              "rework_count": checkpoint.get(
                                  "rework_count", 0),
                              "total_score": checkpoint.get("last_total")}
                    await save(result=result)
                    await transition(
                        "QUARANTINED",
                        "合规未通过（平台红线）：已归档但阻断发布包，"
                        "须改稿复审通过后才能发布")
                    await finish_auto_continue()
                    return result
                from .publishing import add_chapter_to_publish_queue
                await add_chapter_to_publish_queue(db, project, chapter_id, task_id=task_id)
                await db.col("chapters").update_one(
                    {"_id": chapter_id, "status": "ARCHIVED"}, {"$set": {
                    "status": "PUBLISH_PENDING", "publish_status": "PUBLISH_PENDING", "updated_at": now()}})
                checkpoint["stage"] = "done"
                result = {"chapter_id": chapter_id, "chapter_number": chapter_number,
                          "title": checkpoint.get("current_title"), "versions": checkpoint.get("current_version_number"),
                          "rework_count": checkpoint.get("rework_count", 0), "rounds": checkpoint.get("round", 0),
                          "total_score": checkpoint.get("last_total"), "archive_path": checkpoint.get("archive_path")}
                await save(result=result)
                await transition("PUBLISH_PENDING", "进入发布准备队列（无平台正式授权，保持待发布状态）")
                # 自动续写（默认关）：开启且未达上限/目标/费用上限时幂等排下一章
                await finish_auto_continue()
                return result

            logger.warning("unknown checkpoint stage %r, resetting to context",
                           checkpoint.get("stage"))
            checkpoint["stage"] = "context"
            await save()
    except TaskPaused:
        fresh = await _refresh_task(db, task_id)
        # 暂停不消耗 attempts（claim 时已 +1，此处退回）
        await db.transition_task(fresh, "PENDING", "用户暂停，已保留断点", extra_set={
            "locked_by": None, "execution_token": None, "lease_expires_at": None},
            expect=_expect(), inc={"attempts": -1})
        return {"paused": True}
    except TaskCancelled:
        fresh = await _refresh_task(db, task_id)
        ok = await db.transition_task(fresh, "FAILED", "用户取消任务", extra_set={
            "error": "用户取消任务", "locked_by": None, "execution_token": None,
            "lease_expires_at": None}, expect=_expect())
        if ok:
            await cancel_split_children(db, task_id)
            # 取消后章节状态收尾：未归档/未隔离章节置 FAILED，不停留在 RUNNING
            await db.col("chapters").update_one(
                {"_id": chapter_id,
                 "status": {"$nin": ARCHIVED_STATUSES + ["QUARANTINED"]}},
                {"$set": {"status": "FAILED", "publish_status": "blocked",
                          "updated_at": now()}})
            await stop_auto_continue(db, project_id,
                                     f"第{chapter_number}章任务被用户取消，自动续写停止")
        return {"cancelled": True}
