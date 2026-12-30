"""章节生产引擎：状态机、断点检查点、自动返工（最多3轮）、记忆更新、归档与发布准备。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

from . import checks, config
from .agents import (compliance_review_agent, memory_agent, originality_review_agent,
                     plot_agent, quality_review_agent, reviser_agent, scene_plan_agent, writer_agent)
from .context import build_chapter_context
from .db import Database, DuplicateKeyError
from .llm import LLMError
from .utils import count_cjk_words, iso, new_id, now, shingle_hashes, task_type_cn, write_text_lf

logger = logging.getLogger("novelfactory.production")

STAGE_PROGRESS = {"start": 0, "context": 5, "scene_plan": 15, "draft": 35, "review": 55, "revising": 60,
                  "memory": 80, "archive": 90, "publish_prep": 95, "done": 100, "quarantined": 100, "failed": 100}


class TaskPaused(Exception):
    pass


class TaskCancelled(Exception):
    pass


class LeaseLost(Exception):
    """租约已转移给其他 worker，旧执行体必须中止写入（fencing）。"""


async def enqueue_task(db: Database, project_id: str | None, task_type: str, payload: dict,
                       *, priority: int = 5, idempotency_key: str | None = None,
                       parent_task_id: str | None = None, agent: str = "orchestrator",
                       max_rework: int | None = None) -> tuple[dict, bool]:
    """创建任务；相同 project_id + idempotency_key 已存在时直接返回旧任务（幂等）。返回 (task, created)。"""
    if idempotency_key:
        existing = await db.col("agent_tasks").find_one({"project_id": project_id, "idempotency_key": idempotency_key})
        if existing:
            existing["_deduplicated"] = True
            return existing, False
    settings = await db.get_settings()
    doc = {
        "_id": new_id("task_"), "project_id": project_id, "task_type": task_type, "status": "PENDING",
        "priority": int(priority), "payload": payload or {}, "checkpoint": {}, "progress": 0,
        "attempts": 0, "max_attempts": 3, "rework_count": 0,
        "max_rework": int(max_rework if max_rework is not None else settings.get("max_rework_rounds", 3)),
        "paused": False, "cancel_requested": False, "locked_by": None, "lease_expires_at": None,
        "error": None, "result": None, "cost": 0.0, "tokens": 0, "idempotency_key": idempotency_key,
        "parent_task_id": parent_task_id, "agent": agent, "created_at": now(), "updated_at": now(),
        "started_at": None, "finished_at": None, "resume_count": 0,
    }
    try:
        await db.col("agent_tasks").insert_one(doc)
    except DuplicateKeyError:
        if not idempotency_key:
            raise
        existing = await db.col("agent_tasks").find_one({"project_id": project_id, "idempotency_key": idempotency_key})
        if existing:
            existing["_deduplicated"] = True
            return existing, False
        raise
    await db.col("task_logs").insert_one({
        "_id": new_id("tlog_"), "task_id": doc["_id"], "project_id": project_id, "from_status": None,
        "to_status": "PENDING", "reason": f"创建任务：{task_type_cn(task_type)}", "created_at": now()})
    await db.log("task", f"创建任务：{task_type_cn(task_type)}", project_id=project_id, task_id=doc["_id"], status="PENDING")
    return doc, True


async def _save_checkpoint(db: Database, task_id: str, checkpoint: dict,
                           locked_by: str | None = None, **fields) -> None:
    update = {"checkpoint": checkpoint, "updated_at": now(),
              "progress": STAGE_PROGRESS.get(checkpoint.get("stage", ""), 0)}
    update.update(fields)
    query: dict = {"_id": task_id}
    if locked_by:
        query["locked_by"] = locked_by  # fencing：租约转移后旧执行体写不进去
    res = await db.col("agent_tasks").update_one(query, {"$set": update})
    if locked_by and res.matched_count == 0:
        raise LeaseLost("任务租约已转移，旧执行体中止")


async def _refresh_task(db: Database, task_id: str) -> dict:
    return await db.col("agent_tasks").find_one({"_id": task_id})


async def _pause_if_requested(db: Database, task_id: str,
                              locked_by: str | None = None) -> bool:
    fresh = await _refresh_task(db, task_id)
    if locked_by and fresh.get("locked_by") not in (None, locked_by):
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
    if path.exists() and content in path.read_text(encoding="utf-8", errors="ignore"):
        return str(path)
    # 不存在或半成品（崩溃截断）：临时文件 + 原子 rename
    text = f"# 第{chapter_number}章 {title}\n\n> 作品：{project.get('name')} | 版本：v{version_number} | 归档时间：{iso(now())}\n\n{content}\n"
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
                       extra: dict | None = None) -> dict:
    """落章节版本（幂等）：同 chapter+version 已存在则复用已落版本。

    覆盖「版本已落库、checkpoint 未保存就崩溃」的重跑场景，不撞唯一索引，
    调用方应以返回文档的 title/content 为准。
    """
    existing = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "version_number": version_number})
    if existing:
        return existing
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

    async def save(**fields):
        await _save_checkpoint(db, task_id, checkpoint, locked_by=owner, **fields)

    async def check_point():
        await _pause_if_requested(db, task_id, locked_by=owner)

    async def transition(to_status: str, reason: str, **extra):
        nonlocal task
        fresh = await _refresh_task(db, task_id)
        ok = await db.transition_task(fresh, to_status, reason, extra_set=extra or None,
                                      expect={"locked_by": owner} if owner else None)
        if owner and not ok:
            raise LeaseLost("任务租约已转移，旧执行体中止")
        task = await _refresh_task(db, task_id)
        if to_status in ("PUBLISH_PENDING", "PUBLISHED", "FAILED", "QUARANTINED"):
            await db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {"finished_at": now()}})

    # 幂等：已归档/待发布/已发布的章节不重复生产
    existing = await db.col("chapters").find_one({"project_id": project_id, "chapter_number": chapter_number})
    # 从 memory/archive/publish_prep 断点恢复时章节可能已 ARCHIVED，不能在此跳过，
    # 否则发布队列永远补不上；这些阶段本身幂等，继续走完即可。
    if existing and existing.get("status") == "PUBLISHED":
        # 已发布章节任何断点重入都不得降级
        checkpoint["stage"] = "done"
        await save()
        await transition("PUBLISHED", "章节已发布，幂等跳过")
        return {"skipped": True, "chapter_id": existing["_id"], "status": "PUBLISHED"}
    if (existing and existing.get("status") in ("ARCHIVED", "PUBLISH_PENDING")
            and checkpoint.get("stage") not in ("memory", "archive", "publish_prep")):
        final_status = existing.get("status")
        checkpoint["stage"] = "done"
        await save()
        await db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {
            "result": {"chapter_id": existing["_id"], "chapter_number": chapter_number, "already_produced": True}}})
        await transition(final_status, "章节已存在，幂等跳过重复生产")
        return {"skipped": True, "chapter_id": existing["_id"], "status": final_status}

    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    if existing and existing.get("status") == "QUARANTINED":
        await transition("QUARANTINED", "章节已被合规隔离，需人工处理后才能重新生产")
        return {"quarantined": True, "chapter_id": existing["_id"]}

    # 新章节用确定性 ID：草稿版本已落库但章节文档未建时崩溃，重跑仍是同一 chapter_id
    chapter_id = existing["_id"] if existing else _det_id("chap_", project_id, chapter_number)

    # 终态/失败断点显式处理，不落入未知阶段重置丢弃返工成果
    _stage0 = checkpoint.get("stage")
    if _stage0 == "done":
        return checkpoint.get("result") or {"done": True}
    if _stage0 == "quarantined":
        return {"quarantined": True, "chapter_id": chapter_id}
    if _stage0 == "failed":
        # 人工重试：保留最新返工稿，从审查继续并重置返工计数
        checkpoint.update({"stage": "review", "rework_count": 0, "round": 0})
        await save()
        if existing and existing.get("status") == "FAILED":
            await db.col("chapters").update_one(
                {"_id": chapter_id, "status": "FAILED"},
                {"$set": {"status": "REVIEWING", "updated_at": now()}})

    try:
        while True:
            await check_point()
            stage = checkpoint.get("stage", "start")
            ctx = await build_chapter_context(db, project_id, chapter_number)

            # ---------- 1. 获取上下文 + 确保章节计划 ----------
            if stage in ("start", "context"):
                await _ensure_chapter_plan(db, project, chapter_number, task_id)
                ctx = await build_chapter_context(db, project_id, chapter_number)
                if not ctx.get("chapter_plan"):
                    raise LLMError("无法获取本章剧情计划")
                checkpoint["stage"] = "scene_plan"
                await save()
                stage = "scene_plan"

            # ---------- 2. 场景计划 ----------
            if stage == "scene_plan":
                if not checkpoint.get("scene_plan"):
                    sp = await scene_plan_agent(db, ctx, task_id)
                    checkpoint["scene_plan"] = sp.get("scenes", []) if isinstance(sp, dict) else sp
                    await save()
                checkpoint["stage"] = "draft"
                await save()
                stage = "draft"

            # ---------- 3. 主笔生成正文（草稿） ----------
            if stage == "draft":
                scene_plan = {"scenes": checkpoint.get("scene_plan", [])}
                _existing_ver = await db.col("chapter_versions").find_one(
                    {"chapter_id": chapter_id, "version_number": 1})
                if _existing_ver:
                    draft = {"title": _existing_ver.get("title", ""), "content": _existing_ver.get("content", "")}
                else:
                    draft = await writer_agent(db, ctx, scene_plan, task_id)
                content = draft["content"]
                ver = await _add_version(db, chapter_id, project_id, chapter_number, 1, draft["title"], content,
                                         "draft", task_id)
                # 断点重入复用了已落版本时，以已落版本的标题/正文为准
                content = ver.get("content", content)
                draft = {**draft, "title": ver.get("title", draft["title"]), "content": content}
                checkpoint.update({"stage": "review", "current_title": draft["title"], "current_content": content,
                                   "current_version_id": ver["_id"], "current_version_number": 1,
                                   "round": 0, "rework_count": 0, "version_history": [ver["_id"]]})
                base_set = {"project_id": project_id, "chapter_number": chapter_number,
                            "title": draft["title"], "content": content, "word_count": count_cjk_words(content),
                            "status": "REVIEWING", "current_version_id": ver["_id"], "version_count": 1,
                            "updated_at": now()}
                await db.col("chapters").update_one(
                    {"_id": chapter_id},
                    {"$set": base_set,
                     "$setOnInsert": {"created_at": now(), "summary": "",
                                      "characters": [], "events": [], "character_changes": [],
                                      "timeline_changes": [], "foreshadow_changes": [],
                                      "review_ids": [], "model_records": [],
                                      "originality_check_id": None, "compliance_check_id": None,
                                      "archive_path": None, "publish_status": "not_ready"}},
                    upsert=True)
                await save()
                stage = "review"

            # ---------- 4. 审查 / 返工循环 ----------
            while checkpoint.get("stage") in ("review", "revising"):
                await check_point()
                # ---- 返工 ----
                if checkpoint.get("stage") == "revising":
                    rnd = int(checkpoint.get("rework_count", 0)) + 1
                    ver_no = int(checkpoint.get("current_version_number", 1)) + 1
                    _existing_ver = await db.col("chapter_versions").find_one(
                        {"chapter_id": chapter_id, "version_number": ver_no})
                    if _existing_ver:
                        draft = {"title": _existing_ver.get("title", ""),
                                 "content": _existing_ver.get("content", ""), "changes": []}
                    else:
                        draft = await reviser_agent(db, ctx, checkpoint["current_content"],
                                                    checkpoint.get("pending_issues", []), rnd, task_id)
                    ver = await _add_version(db, chapter_id, project_id, chapter_number, ver_no,
                                             draft["title"], draft["content"], "revision", task_id,
                                             {"round": rnd, "changes": draft.get("changes", []),
                                              "addressed_issues": checkpoint.get("pending_issues", [])})
                    draft = {**draft, "title": ver.get("title", draft["title"]),
                             "content": ver.get("content", draft["content"])}
                    checkpoint.update({"current_title": draft["title"], "current_content": draft["content"],
                                       "current_version_id": ver["_id"], "current_version_number": ver_no,
                                       "rework_count": rnd, "pending_issues": [], "stage": "review"})
                    _hist = checkpoint.setdefault("version_history", [])
                    if ver["_id"] not in _hist:
                        _hist.append(ver["_id"])
                    await db.col("chapters").update_one({"_id": chapter_id}, {"$set": {
                        "title": draft["title"], "content": draft["content"],
                        "word_count": count_cjk_words(draft["content"]), "current_version_id": ver["_id"],
                        "version_count": ver_no, "status": "RUNNING", "updated_at": now()}})
                    await save()
                    await db.transition_task(await _refresh_task(db, task_id), "RUNNING",
                                             f"第{rnd}轮返工完成，重新进入审查", extra_set={"rework_count": rnd})
                    continue

                # ---- 本轮审查 ----
                text = checkpoint["current_content"]
                title = checkpoint["current_title"]
                ver_no = int(checkpoint.get("current_version_number", 1))
                round_no = int(checkpoint.get("round", 0)) + 1
                fresh = await _refresh_task(db, task_id)
                if fresh.get("status") != "REVIEWING":
                    await db.transition_task(fresh, "REVIEWING", f"第{round_no}轮审查开始")
                await save()

                # 三路审查并行：质量（LLM+确定性）/ 原创（候选比对+LLM）/ 合规（LLM+初筛提示）
                # 任一路异常不丢其他路结果：成功路先落库，再把错误抛给任务层如实记录。
                heur = checks.quality_heuristics(text, word_count_min=wc_min, word_count_max=wc_max)
                prev_tail = ctx.get("previous_chapter_tail", "")
                dup_open = checks.check_duplicate_opening(text, prev_tail)
                contradictions = checks.detect_contradictions(text, ctx)
                det_issues = heur["issues"] + dup_open + contradictions
                current_hashes = shingle_hashes(text)
                own_docs, other_docs = await _originality_candidates(
                    db, project_id, chapter_number, current_hashes)
                internal_sim = checks.originality_similarity(text, own_docs, current_hashes)
                cross_sim = checks.originality_similarity(text, other_docs, current_hashes)
                pre_hits = checks.compliance_prefilter(text)

                # 断点复用：本轮已落库的审查文档直接复用判定，不重调模型、不翻转结论
                _rev_id = _det_id("rev_", task_id, round_no, ver_no)
                _orig_id = _det_id("orig_", task_id, round_no, ver_no)
                _comp_id = _det_id("comp_", task_id, round_no, ver_no)
                _prev_rev, _prev_orig, _prev_comp = await asyncio.gather(
                    db.col("reviews").find_one({"_id": _rev_id}),
                    db.col("originality_checks").find_one({"_id": _orig_id}),
                    db.col("compliance_checks").find_one({"_id": _comp_id}))
                _leg_timeout = max(60, int(settings.get("task_timeout_seconds") or 600) * 4 // 5)

                async def _leg(coro):
                    return await asyncio.wait_for(coro, timeout=_leg_timeout)

                async def _q():
                    if _prev_rev and _prev_rev.get("source") == "llm+deterministic":
                        return {"scores": _prev_rev.get("scores", {}),
                                "llm_total": _prev_rev.get("total", 0),
                                "issues": [], "summary": _prev_rev.get("summary", ""),
                                "llm": _prev_rev.get("model") or {}, "_reused": True,
                                "_prev_issues": _prev_rev.get("issues", [])}
                    return await _leg(quality_review_agent(
                        db, ctx, text, title, task_id=task_id, round_no=round_no,
                        version_number=ver_no))

                async def _o():
                    if _prev_orig and _prev_orig.get("source") != "deterministic_only":
                        return {"issues": [], "risk_level": _prev_orig.get("risk_level", "低"),
                                "similarities": _prev_orig.get("similarities", []),
                                "summary": _prev_orig.get("summary", ""), "_reused": True,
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
                    issues = (q.get("_prev_issues") if q.get("_reused")
                              else checks.merge_issues(det_issues, q["issues"]))
                    # 通过规则收敛：质量分达到阈值，且没有 critical（任意来源）或确定性硬伤（critical/major）。
                    # LLM 审查给出的 major 作为返工/优化建议：低分时仍触发返工；分数已达标时不因吹毛求疵的
                    # 新 major 无限否决，避免审查模型每轮移动球门导致永远无法通过。
                    det_hard = any(i.get("severity") in ("critical", "major") for i in det_issues)
                    hard_fail = det_hard or any(i.get("severity") == "critical" for i in issues)
                    q_passed = (q["llm_total"] >= pass_score) and not hard_fail
                    review_doc = {
                        "_id": _det_id("rev_", task_id, round_no, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "task_id": task_id, "version_number": ver_no,
                        "round": round_no, "source": "llm+deterministic", "scores": q["scores"],
                        "total": q["llm_total"], "passed": q_passed,
                        "issues": issues, "deterministic_issues": det_issues,
                        "hard_rule_failed": hard_fail, "summary": q["summary"],
                        "model": {"model_config_id": q["llm"].get("model_config_id"),
                                  "model_name": q["llm"].get("model_name"),
                                  "call_id": q["llm"].get("call_id")},
                        "created_at": now(),
                    }
                    await _upsert_preserve(db, "reviews", review_doc)

                if isinstance(o_res, Exception):
                    leg_errors.append(f"原创性审查失败：{o_res}")
                else:
                    o = o_res
                    o_issues = list(o.get("_prev_issues") if o.get("_reused") else o["issues"])
                    for d in ([] if o.get("_reused") else heur["duplicate_paragraphs"]):
                        o_issues.append({"type": "项目内重复", "severity": "major", "evidence": d["evidence"],
                                         "suggestion": "删除或改写重复段落"})
                    for s_ in ([] if o.get("_reused") else internal_sim["top"][:2]):
                        if s_["score"] >= float(settings.get("originality_internal_threshold", 0.55)):
                            o_issues.append({"type": "项目内章节相似", "severity": "major",
                                             "evidence": f"与第{s_['chapter_number']}章《{s_['title']}》8-gram 重合度 {s_['score']}",
                                             "suggestion": "改写高度相似片段"})
                    for s_ in ([] if o.get("_reused") else cross_sim["top"][:2]):
                        if s_["score"] >= float(settings.get("originality_cross_threshold", 0.55)):
                            o_issues.append({"type": "跨项目相似", "severity": "major",
                                             "evidence": f"与其他项目章节 8-gram 重合度 {s_['score']}",
                                             "suggestion": "核实是否为过度借鉴并改写"})
                    # 原创性硬性否决：高风险、critical，或系统确定性查出的重复/相似；LLM 的普通 major 建议
                    # 保留在报告中但不无限阻断（真正高风险或 critical 仍按原规则拦截）。
                    o_det_hard = any(i.get("type") in ("项目内重复", "项目内章节相似", "跨项目相似") for i in o_issues)
                    o_hard = (o.get("risk_level") == "高" or o_det_hard
                              or any(i.get("severity") == "critical" for i in o_issues))
                    o_passed = (internal_sim["max_score"] < float(settings.get("originality_internal_threshold", 0.55))
                                and cross_sim["max_score"] < float(settings.get("originality_cross_threshold", 0.55))
                                and not o_hard)
                    orig_doc = {
                        "_id": _det_id("orig_", task_id, round_no, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "task_id": task_id, "version_number": ver_no,
                        "round": round_no, "internal_similarity": internal_sim, "cross_similarity": cross_sim,
                        "duplicate_paragraphs": heur["duplicate_paragraphs"], "risk_level": o.get("risk_level", "低"),
                        "issues": o_issues, "similarities": o.get("similarities", []), "passed": o_passed,
                        "notes": "本检测基于 8-gram 片段重合与模型审查，仅用于风险提示，不构成绝对原创证明。",
                        "summary": o.get("summary", ""), "created_at": now(),
                    }
                    await _upsert_preserve(db, "originality_checks", orig_doc)

                if isinstance(c_res, Exception):
                    leg_errors.append(f"合规审查失败：{c_res}")
                else:
                    c = c_res
                    # 初筛命中只是 minor 提示，不单独触发隔离；以合规 Agent 判定为准
                    violations = (c.get("_prev_violations") if c.get("_reused")
                                  else checks.merge_issues(c["violations"], pre_hits))
                    c_hard = (not c["passed"]) or any(
                        v.get("severity") in ("critical", "major") for v in violations
                        if v not in pre_hits)
                    c_passed = not c_hard
                    comp_doc = {
                        "_id": _det_id("comp_", task_id, round_no, ver_no),
                        "project_id": project_id, "chapter_id": chapter_id,
                        "chapter_number": chapter_number, "task_id": task_id, "version_number": ver_no,
                        "round": round_no, "passed": c_passed, "risk_level": c.get("risk_level", "低"),
                        "violations": violations, "prefilter_hits": pre_hits, "summary": c.get("summary", ""),
                        "resolution": None, "created_at": now(),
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
                await db.col("chapters").update_one({"_id": chapter_id}, {"$set": chapter_review_set})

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
                    raise LLMError("；".join(leg_errors))

                # 合规不通过：一票否决并隔离
                if not c_passed:
                    await db.col("chapters").update_one({"_id": chapter_id}, {"$set": {
                        "status": "QUARANTINED", "publish_status": "quarantined", "updated_at": now()}})
                    checkpoint.update({"stage": "quarantined", "round": round_no,
                                       "pending_issues": issues + violations})
                    await save(error="合规审查未通过，章节已隔离")
                    await transition("QUARANTINED", f"合规审查一票否决：{c.get('summary') or '存在违规风险'}")
                    return {"quarantined": True, "chapter_id": chapter_id, "compliance_id": comp_doc["_id"]}

                checkpoint["round"] = round_no

                if q_passed and o_passed:
                    checkpoint.update({"stage": "memory", "pending_issues": [],
                                       "quality_review_id": review_doc["_id"], "originality_check_id": orig_doc["_id"],
                                       "compliance_check_id": comp_doc["_id"], "last_scores": q["scores"],
                                       "last_total": q["llm_total"]})
                    await save()
                    await transition("APPROVED", f"第{round_no}轮审查通过（质量 {q['llm_total']} 分，原创性低风险，合规通过）")
                    break  # 跳出审查循环 -> memory 阶段

                # 未通过：判断返工轮次
                rework_done = int(checkpoint.get("rework_count", 0))
                if rework_done >= max_rework:
                    checkpoint.update({"stage": "failed", "round": round_no,
                                       "pending_issues": issues + o_issues})
                    await save(error=f"返工 {rework_done} 轮后仍未通过审查，进入人工异常队列")
                    await db.col("chapters").update_one({"_id": chapter_id}, {"$set": {
                        "status": "FAILED", "publish_status": "blocked", "updated_at": now()}})
                    await transition("FAILED", f"返工 {rework_done} 轮后仍未通过（质量分 {q['llm_total']}），进入人工异常队列")
                    return {"failed": True, "chapter_id": chapter_id, "reviews": round_no}

                checkpoint.update({"stage": "revising", "pending_issues": issues + o_issues})
                await save()
                await transition("REVISING", f"第{round_no}轮审查未通过（质量分 {q['llm_total']}，硬性问题 {hard_fail}，原创性 {o_passed}），进入第{rework_done + 1}轮返工")
                # 进入下一轮 while -> revising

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
                        "unresolved_conflicts": mem.get("unresolved_conflicts", []), "created_at": now(),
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
                               "unresolved_conflicts": mem_doc.get("unresolved_conflicts", [])}

                # 更新人物当前状态（后续章节上下文读取最新状态）；同一人物在单章内多次变化只递增一次版本
                changes_by_char: dict[str, list[dict]] = {}
                for ch in mem.get("character_changes", []) or []:
                    name = ch.get("character")
                    field = ch.get("field")
                    if not name or not field:
                        continue
                    changes_by_char.setdefault(name, []).append(ch)
                for name, changes in changes_by_char.items():
                    for _attempt in range(3):
                        char = await db.col("characters").find_one(
                            {"project_id": project_id, "name": name})
                        if not char:
                            break
                        if mem_doc["_id"] in (char.get("applied_memory_ids") or []):
                            break  # 已应用，不重复递增版本
                        st = dict(char.get("current_state") or {})
                        for ch in changes:
                            field = ch.get("field")
                            to = ch.get("to", "")
                            if field in ("location", "condition", "goal"):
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
                    {"_id": checkpoint["current_version_id"]}, {"$set": {"is_final": True, "source": "final"}})
                await db.col("chapters").update_one(
                    {"_id": chapter_id, "status": {"$ne": "PUBLISHED"}}, {"$set": {
                    "title": title, "content": text, "summary": mem.get("summary", ""),
                    "word_count": count_cjk_words(text), "status": "ARCHIVED",
                    "current_version_id": checkpoint["current_version_id"], "version_count": ver_no,
                    "characters": mem.get("characters", []), "events": mem.get("events", []),
                    "character_changes": mem.get("character_changes", []),
                    "timeline_changes": mem.get("timeline", []),
                    "foreshadow_changes": mem.get("foreshadow_changes", []),
                    "review_ids": [r["_id"] async for r in db.col("reviews").find({"chapter_id": chapter_id}).sort("created_at", 1)],
                    "model_records": [r async for r in db.col("agent_runs").find({"task_id": task_id}, {
                        "agent": 1, "model_name": 1, "model_config_id": 1, "call_id": 1, "cost": 1, "created_at": 1})],
                    "originality_check_id": checkpoint.get("originality_check_id"),
                    "compliance_check_id": checkpoint.get("compliance_check_id"),
                    # 归档时预计算原创性 8-gram 哈希，后续审查按索引取候选
                    "shingle_hashes": shingle_hashes(text), "shingle_backfilled": True,
                    "archive_path": archive_path, "archived_at": now(), "publish_status": "not_ready",
                    "stats": {"total_score": checkpoint.get("last_total"), "scores": checkpoint.get("last_scores"),
                              "rework_count": checkpoint.get("rework_count", 0), "rounds": checkpoint.get("round", 0)},
                    "updated_at": now()}})
                checkpoint["stage"] = "publish_prep"
                await save()
                await transition("ARCHIVED", f"定稿归档（v{ver_no}），记忆已更新（v{mem_version}）")

            # ---------- 7. 发布准备队列 ----------
            if checkpoint.get("stage") == "publish_prep":
                await check_point()
                from .publishing import add_chapter_to_publish_queue
                await add_chapter_to_publish_queue(db, project, chapter_id, task_id=task_id)
                await db.col("chapters").update_one(
                    {"_id": chapter_id, "status": {"$ne": "PUBLISHED"}}, {"$set": {
                    "status": "PUBLISH_PENDING", "publish_status": "PUBLISH_PENDING", "updated_at": now()}})
                checkpoint["stage"] = "done"
                result = {"chapter_id": chapter_id, "chapter_number": chapter_number,
                          "title": checkpoint.get("current_title"), "versions": checkpoint.get("current_version_number"),
                          "rework_count": checkpoint.get("rework_count", 0), "rounds": checkpoint.get("round", 0),
                          "total_score": checkpoint.get("last_total"), "archive_path": checkpoint.get("archive_path")}
                await save(result=result)
                await transition("PUBLISH_PENDING", "进入发布准备队列（无平台正式授权，保持待发布状态）")
                return result

            logger.warning("unknown checkpoint stage %r, resetting to context",
                           checkpoint.get("stage"))
            checkpoint["stage"] = "context"
            await save()
    except TaskPaused:
        fresh = await _refresh_task(db, task_id)
        await db.transition_task(fresh, "PENDING", "用户暂停，已保留断点", extra_set={
            "locked_by": None, "lease_expires_at": None},
            expect={"locked_by": owner} if owner else None)
        return {"paused": True}
    except TaskCancelled:
        fresh = await _refresh_task(db, task_id)
        await db.transition_task(fresh, "FAILED", "用户取消任务", extra_set={
            "error": "用户取消任务", "locked_by": None, "lease_expires_at": None},
            expect={"locked_by": owner} if owner else None)
        return {"cancelled": True}
