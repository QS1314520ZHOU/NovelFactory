"""番茄短故事 API：与长篇 projects/chapters 数据隔离的独立资源。

契约（字段勿改名）：列表/创建/详情/更新/删除/生成/投稿状态回填/投稿包。
生成复用 agent_tasks（task_type=write_short_story，project_id=story id，
payload={story_id}）；同故事活跃任务防重复。实际字数<6000 或已淘汰时
不可标 submitted/signed。
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import short_story as ss
from ..attribution import ensure_attribution, model_summary
from ..db import Database, DuplicateKeyError
from ..deps import get_db, ok
from ..utils import new_id, now, page_args, paged, serialize

router = APIRouter(prefix="/short-stories", tags=["short-stories"])
ACTIVE_TASK_STATUSES = ["PENDING", "RUNNING", "REVIEWING", "REVISING"]


class ShortStoryCreate(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    subtitle: str | None = Field(default=None, max_length=120)
    synopsis: str | None = Field(default=None, max_length=2000)
    genre: str | None = Field(default=None, max_length=30)
    target_tier: str | None = None
    target_words: int | None = None
    premise: str | None = Field(default=None, max_length=5000)
    topic_candidate_id: str | None = None
    tags: list[str] | None = None


class ShortStoryUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    subtitle: str | None = Field(default=None, max_length=120)
    synopsis: str | None = Field(default=None, max_length=2000)
    genre: str | None = Field(default=None, max_length=30)
    target_tier: str | None = None
    target_words: int | None = None
    premise: str | None = Field(default=None, max_length=5000)
    tags: list[str] | None = None


class SubmissionMetricsIn(BaseModel):
    reads: float | None = Field(default=None, ge=0)
    signed: bool | None = None
    income: float | None = Field(default=None, ge=0)
    # 前端字段名为 revenue，与 income 同义双收双写
    revenue: float | None = Field(default=None, ge=0)
    earnings: float | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=500)


class SubmissionStatusIn(BaseModel):
    submission_status: str | None = None
    note: str | None = Field(default=None, max_length=1000)
    metrics: SubmissionMetricsIn | None = None


def _clean_tags(tags) -> list[str]:
    out = []
    for t in tags or []:
        t = str(t or "").strip()[:20]
        if t and t not in out:
            out.append(t)
    return out[:10]


def _resolve_target(target_tier, target_words) -> tuple[str, int]:
    """档位决策：先定档再策划，默认/优先超短（8000-24900）。

    只给字数时按字数推档；只给档位时用该档默认字数；都不给默认超短。
    档位与字数不一致直接 400，不带着错档位进入策划。
    """
    if target_tier is None and target_words is not None:
        for tier, (lo, hi) in ss.TIER_RANGES.items():
            if lo <= int(target_words) <= hi:
                target_tier = tier
                break
        if target_tier is None:
            raise HTTPException(
                status_code=400,
                detail="target_words 不在超短8000-24900或中短25000-80000活动档位内")
    tier = target_tier or "ultra_short"
    words = int(target_words) if target_words is not None \
        else ss.DEFAULT_TARGET_WORDS.get(tier, 12000)
    try:
        ss.validate_target(tier, words)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return tier, words


async def _get_story(db: Database, story_id: str) -> dict:
    story = await db.col("short_stories").find_one({"_id": story_id})
    if not story:
        raise HTTPException(status_code=404, detail="短故事不存在")
    return story


async def _get_story_recovered(db: Database, story_id: str) -> dict:
    """取稿并惰性复核存量淘汰稿：投稿线调整后达标的自动恢复 ready
    （不调用模型、不重跑生成），不达标保持 eliminated。"""
    return await ss.recover_eliminated_story(
        db, await _get_story(db, story_id))


async def _active_task(db: Database, story_id: str) -> dict | None:
    return await db.col("agent_tasks").find_one({
        "task_type": "write_short_story", "payload.story_id": story_id,
        "status": {"$in": ACTIVE_TASK_STATUSES}},
        sort=[("created_at", -1)])


async def _latest_task(db: Database, story_id: str) -> dict | None:
    return await db.col("agent_tasks").find_one(
        {"task_type": "write_short_story", "payload.story_id": story_id},
        sort=[("created_at", -1)])


@router.get("")
async def list_short_stories(page: int = 1, page_size: int = 12,
                             status: str = "", genre: str = "",
                             search: str = "", submission_status: str = "",
                             db: Database = Depends(get_db)):
    q: dict = {}
    if status:
        q["status"] = status
    else:
        q["status"] = {"$ne": "archived"}  # 清理归档默认不进列表
    if genre:
        q["genre"] = genre
    if submission_status:
        q["submission_status"] = submission_status
    if search:
        pat = {"$regex": re.escape(search), "$options": "i"}
        q["$or"] = [{"title": pat}, {"synopsis": pat},
                    {"premise": pat}, {"genre": pat}]
    total = await db.col("short_stories").count_documents(q)
    skip, limit = page_args(page, page_size)
    rows = [s async for s in
            db.col("short_stories").find(q, {"content": 0, "reviews": 0,
                                             "generation_segments": 0,
                                             "shingle_hashes": 0})
            .sort("updated_at", -1).skip(skip).limit(limit)]
    # 本页存量淘汰稿惰性复核（需正文核档位，单独取全文）；恢复的
    # 从 eliminated 筛选总数中扣除，刷新后分页自然修正
    for i, row in enumerate(rows):
        if row.get("status") == "eliminated":
            full = await db.col("short_stories").find_one({"_id": row["_id"]})
            if full:
                out = await ss.recover_eliminated_story(db, full)
                if out.get("status") != "eliminated":
                    rows[i] = {k: v for k, v in out.items()
                               if k not in ("content", "reviews",
                                            "generation_segments",
                                            "shingle_hashes")}
                    if status == "eliminated":
                        total = max(0, total - 1)
    items = [ss.serialize_story(s) for s in rows]
    data = paged(items, total, page, page_size)
    data["genres"] = ss.SUGGESTED_GENRES
    data["statuses"] = list(ss.STATUSES)
    data["submission_statuses"] = list(ss.SUBMISSION_STATUSES)
    data["target_tiers"] = [
        {"key": k, "label": ss.TIER_LABELS[k], "range": list(v),
         "default_words": ss.DEFAULT_TARGET_WORDS[k]}
        for k, v in ss.TIER_RANGES.items()]
    return ok(data)


@router.post("")
async def create_short_story(payload: ShortStoryCreate,
                             db: Database = Depends(get_db)):
    title = (payload.title or "").strip()
    synopsis = (payload.synopsis or "").strip()
    premise = (payload.premise or "").strip()
    genre = (payload.genre or "").strip()
    tags = _clean_tags(payload.tags)
    topic_snapshot = None
    if payload.topic_candidate_id:
        cand = await db.col("topic_candidates").find_one(
            {"_id": payload.topic_candidate_id})
        if not cand:
            raise HTTPException(status_code=404, detail="市场选题候选不存在")
        # 从市场候选转入：填充字段，不改候选状态，仅标记已转短故事
        title = title or str(cand.get("title") or "").strip()
        genre = genre or str(cand.get("genre") or "").strip()
        premise = premise or str(cand.get("premise") or "").strip()
        synopsis = synopsis or premise
        if not tags and genre:
            tags = [genre]
        topic_snapshot = {
            "candidate_id": cand["_id"], "title": cand.get("title"),
            "genre": cand.get("genre"), "premise": cand.get("premise"),
            "core_conflict": cand.get("core_conflict"),
            "hook": cand.get("hook"), "protagonist": cand.get("protagonist"),
            "originality_notes": cand.get("originality_notes"),
            "target_audience": cand.get("target_audience"),
            "source": cand.get("source"),
        }
    if not title:
        raise HTTPException(status_code=400, detail="title 不能为空")
    tier, words = _resolve_target(payload.target_tier, payload.target_words)
    story_id = new_id("story_")
    doc = {
        "_id": story_id, "title": title[:80],
        "subtitle": (payload.subtitle or "").strip()[:120],
        "synopsis": synopsis[:2000], "premise": premise[:5000] or synopsis[:5000],
        "genre": genre[:30] or "其他", "target_tier": tier,
        "target_words": words, "actual_words": 0, "status": "draft",
        "stage": "tier_decision",
        "submission_status": "not_submitted", "submission_note": "",
        "submission_history": [], "submission_metrics": None,
        "tags": tags, "topic_candidate_id": payload.topic_candidate_id,
        "topic_snapshot": topic_snapshot,
        "source": "topic_candidate" if payload.topic_candidate_id else "manual",
        "outline": None, "setting_card": None, "title_candidates": [],
        "content": "", "current_version_id": None,
        "current_version_number": 0, "version_count": 0,
        "reviews": [], "submission_quality": None,
        "submission_package": None, "auto_selected": None,
        "risk_flags": [], "elimination": None,
        "typo_corrections": [], "typo_unresolved": [],
        "active_task_id": None, "error": None, "ready_at": None,
        "submitted_at": None, "submitted_version_number": None,
        "generation_segments": {}, "generation_key": None,
        "progress": {"stage": "tier_decision", "percent": 0,
                     "segments_done": 0, "segments_total": 5},
        "created_at": now(), "updated_at": now(),
    }
    await db.col("short_stories").insert_one(doc)
    if payload.topic_candidate_id:
        await db.col("topic_candidates").update_one(
            {"_id": payload.topic_candidate_id},
            {"$set": {"short_story_id": story_id,
                      "short_story_at": now(), "updated_at": now()}})
    await db.log("short_story",
                 f"创建短故事《{title}》（{ss.TIER_LABELS[tier]}，目标{words}字）",
                 project_id=story_id)
    return ok(ss.serialize_story(doc, detail=True), "短故事已创建")



_TOUTIAO_TITLE_RE = re.compile(r"^【(微头条观点|资讯解读|短故事素材|长篇题材)】")


async def _miscreated_toutiao_stories(db: Database) -> list[dict]:
    """存量误建短故事：头条选题被自动建成短故事且未投稿。

    识别：来源标记 auto_create/头条快照、候选来源为头条热点、
    或标题带头条类型前缀。已投稿/已签约绝不进清理清单。
    """
    rows = [s async for s in db.col("short_stories").find(
        {"submission_status": {"$in": ["not_submitted", None, ""]},
         "status": {"$ne": "archived"}}).sort("created_at", -1)]
    cand_ids = [s["topic_candidate_id"] for s in rows
                if s.get("topic_candidate_id")]
    cands = {}
    if cand_ids:
        cands = {c["_id"]: c async for c in db.col("topic_candidates").find(
            {"_id": {"$in": cand_ids}})}
    out = []
    for s in rows:
        cand = cands.get(s.get("topic_candidate_id")) or {}
        snap = s.get("topic_snapshot") or {}
        reason = ""
        if cand.get("source") == "头条热点" or snap.get("source") == "头条热点":
            reason = "头条选题自动创建"
        elif _TOUTIAO_TITLE_RE.match(s.get("title") or ""):
            reason = "标题带头条选题类型前缀"
        elif s.get("source") == "auto_create" and cand.get("toutiao_type"):
            reason = "头条选题自动创建"
        if not reason:
            continue
        out.append({
            "id": s["_id"], "title": s.get("title") or "",
            "status": s.get("status") or "",
            "submission_status": s.get("submission_status") or "not_submitted",
            "toutiao_type": cand.get("toutiao_type") or "",
            "reason": reason,
            "created_at": serialize(s.get("created_at"))})
    return out


class CleanupIn(BaseModel):
    story_ids: list[str] = Field(default_factory=list, max_length=200)
    action: str = "delete"  # delete | archive
    confirm: bool = False


@router.get("/auto-created-toutiao")
async def list_miscreated_toutiao(db: Database = Depends(get_db)):
    """存量误建清理清单（删除前确认清单，未投稿才可清理）。"""
    items = await _miscreated_toutiao_stories(db)
    return ok({"items": items, "count": len(items)})


@router.post("/auto-created-toutiao/cleanup")
async def cleanup_miscreated_toutiao(payload: CleanupIn,
                                     db: Database = Depends(get_db)):
    """批量清理误建短故事：须 confirm 且只处理清单内未投稿稿。

    生成中的先取消任务再删；归档则置 archived 默认列表不再显示。
    """
    if not payload.confirm:
        raise HTTPException(status_code=400,
                            detail="批量清理须先看清单并确认")
    if payload.action not in ("delete", "archive"):
        raise HTTPException(status_code=400, detail="清理方式只能是删除或归档")
    eligible = {i["id"]: i for i in await _miscreated_toutiao_stories(db)}
    done, skipped = [], []
    for sid in payload.story_ids:
        if sid not in eligible:
            skipped.append(sid)
            continue
        # 先墓碑归档（条件写：仍未投稿才动）再取消任务：worker 的
        # fencing 写回随即失效，防删后继续写/复活；竞态下已投稿跳过
        tomb = await db.col("short_stories").update_one(
            {"_id": sid, "status": {"$ne": "archived"},
             "submission_status": {"$nin": ["submitted", "signed"]}},
            {"$set": {"status": "archived", "active_task_id": None,
                      "updated_at": now()}})
        if not tomb.matched_count:
            skipped.append(sid)
            continue
        await db.col("agent_tasks").update_many(
            {"task_type": "write_short_story", "payload.story_id": sid,
             "status": {"$in": ACTIVE_TASK_STATUSES}},
            {"$set": {"cancel_requested": True, "updated_at": now()}})
        if payload.action == "delete":
            for _ in range(2):  # 删故事前后各扫一遍子集合，防竞态孤儿
                await db.col("short_story_versions").delete_many(
                    {"story_id": sid})
                for col in ("agent_tasks", "task_logs", "agent_runs"):
                    await db.col(col).delete_many({"project_id": sid})
                await db.col("short_stories").delete_one({"_id": sid})
            await db.col("topic_candidates").update_many(
                {"short_story_id": sid},
                {"$unset": {"short_story_id": "", "short_story_at": ""},
                 "$set": {"status": "candidate", "updated_at": now()}})
        done.append(sid)
    await db.log("short_story",
                 f"批量清理头条误建短故事 {len(done)} 篇"
                 f"（{'删除' if payload.action == 'delete' else '归档'}）",
                 level="WARNING")
    return ok({"done": done, "skipped": skipped,
               "action": payload.action}, "清理完成")


@router.get("/{story_id}")
async def get_short_story(story_id: str, db: Database = Depends(get_db)):
    story = await _get_story_recovered(db, story_id)
    versions = []
    async for v in db.col("short_story_versions").find(
            {"story_id": story_id},
            {"content": 0, "shingle_hashes": 0}).sort("version_number", 1):
        item = serialize(v)
        src = v.get("source")
        agent = "quality_reviewer" if src == "typo_correction" else "writer"
        tt = {"draft": "chapter_draft", "revision": "chapter_revise"}.get(src)
        item["model_attribution"] = serialize(await ensure_attribution(
            db, {**v, "project_id": story_id}, agent=agent,
            task_type=tt or ("quality_review" if agent != "writer" else None),
            task_types=None if tt else ["chapter_draft", "chapter_revise"],
            stage=src))
        versions.append(item)
    task = await _latest_task(db, story_id)
    data = ss.serialize_story(story, detail=True, task=task,
                              versions=versions)
    if story.get("outline"):
        data["outline_attribution"] = serialize(await ensure_attribution(
            db, {**story, "project_id": story_id,
                 "model_attribution": story.get("outline_attribution"),
                 "task_id": (task or {}).get("_id")},
            agent="plot_planner", task_type="plot_plan",
            stage="short_story_outline"))
    # 存量审查轮次每路推导
    for entry in data.get("reviews") or []:
        for leg, agent, tt in (("quality", "quality_reviewer", "quality_review"),
                               ("originality", "originality_reviewer", "originality_review"),
                               ("compliance", "compliance_reviewer", "compliance_review")):
            sub = entry.get(leg) or {}
            if not (sub.get("model_attribution") or {}).get("model_name"):
                sub["model_attribution"] = serialize(await ensure_attribution(
                    db, {"task_id": entry.get("task_id"),
                         "project_id": story_id,
                         "created_at": entry.get("created_at")},
                    agent=agent, task_type=tt))
                entry[leg] = sub
        entry["model_attributions"] = {
            leg: (entry.get(leg) or {}).get("model_attribution")
            for leg in ("quality", "originality", "compliance")}
    data["model_composition"] = serialize(await model_summary(
        db, project_id=story_id))
    data["model_summary"] = data["model_composition"]
    cur = next((v for v in versions
                if v.get("version_number") == data.get("current_version_number")),
               None)
    data["model_attribution"] = (cur or {}).get("model_attribution")
    if data.get("submission_package") is not None:
        data["submission_package"]["meta_attribution"] = data.get(
            "outline_attribution")
    return ok(data)


@router.put("/{story_id}")
async def update_short_story(story_id: str, payload: ShortStoryUpdate,
                             db: Database = Depends(get_db)):
    story = await _get_story(db, story_id)
    if story.get("status") in ss.ACTIVE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="短故事生成中不可编辑，请等待完成或取消任务后再改")
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        return ok(ss.serialize_story(story, detail=True), "无变更")
    substantive = any(k in updates for k in
                      ("premise", "genre", "target_tier", "target_words"))
    if substantive and story.get("submission_status") in ("submitted", "signed"):
        raise HTTPException(
            status_code=409,
            detail="已投稿/已签约短故事不可改梗概/题材/档位；"
                   "如需改稿请先把投稿状态改回未投稿")
    clean: dict = {}
    for key in ("title", "subtitle", "synopsis", "genre", "premise"):
        if key in updates and updates[key] is not None:
            clean[key] = str(updates[key]).strip()
    if "title" in clean and not clean["title"]:
        raise HTTPException(status_code=400, detail="title 不能为空")
    if "tags" in updates:
        clean["tags"] = _clean_tags(updates.get("tags"))
    if "target_tier" in updates or "target_words" in updates:
        tier, words = _resolve_target(
            updates.get("target_tier", story.get("target_tier")),
            updates.get("target_words", story.get("target_words")))
        clean["target_tier"], clean["target_words"] = tier, words
    # 梗概/题材/档位变更使已有大纲与分段失效：清掉待重新策划，
    # 已生成正文保留在版本中，状态回 draft 待重新生成。
    invalidate = substantive and any(
        clean.get(k, story.get(k)) != story.get(k)
        for k in ("premise", "genre", "target_tier", "target_words")
        if k in clean)
    if invalidate:
        clean.update({"outline": None, "setting_card": None,
                      "generation_segments": {}, "generation_key": None,
                      "stage": "tier_decision", "error": None,
                      "progress": {"stage": "tier_decision", "percent": 0,
                                   "segments_done": 0, "segments_total": 5}})
        if story.get("status") in ("ready", "eliminated", "failed"):
            clean["status"] = "draft"
            clean["elimination"] = None
    clean["updated_at"] = now()
    query: dict = {"_id": story_id,
                   "status": {"$nin": list(ss.ACTIVE_STATUSES)}}
    if story.get("updated_at") is not None:
        query["updated_at"] = story["updated_at"]
    res = await db.col("short_stories").update_one(query, {"$set": clean})
    if not res.matched_count:
        raise HTTPException(status_code=409,
                            detail="短故事刚被更新或已开始生成，请刷新后重试")
    story = await _get_story(db, story_id)
    task = await _latest_task(db, story_id)
    return ok(ss.serialize_story(story, detail=True, task=task),
              "短故事已更新")


@router.delete("/{story_id}")
async def delete_short_story(story_id: str, db: Database = Depends(get_db)):
    story = await _get_story(db, story_id)
    if story.get("status") in ss.ACTIVE_STATUSES \
            or await _active_task(db, story_id):
        raise HTTPException(status_code=409,
                            detail="短故事生成中不可删除，请先取消任务")
    # 先墓碑归档占位（条件写防与生成认领竞态），再删子集合与故事，
    # 最后二次清扫竞态期间可能落的子记录，无孤儿
    tomb = await db.col("short_stories").update_one(
        {"_id": story_id, "status": {"$nin": list(ss.ACTIVE_STATUSES)}},
        {"$set": {"status": "archived", "active_task_id": None,
                  "updated_at": now()}})
    if not tomb.matched_count:
        raise HTTPException(status_code=409,
                            detail="短故事生成中不可删除，请先取消任务")
    removed = {}
    for _ in range(2):
        res = await db.col("short_story_versions").delete_many(
            {"story_id": story_id})
        if res.deleted_count:
            removed["short_story_versions"] = \
                removed.get("short_story_versions", 0) + res.deleted_count
        for col in ("agent_tasks", "task_logs", "agent_runs"):
            res = await db.col(col).delete_many({"project_id": story_id})
            if res.deleted_count:
                removed[col] = removed.get(col, 0) + res.deleted_count
        await db.col("short_stories").delete_one({"_id": story_id})
    await db.log("short_story", f"删除短故事《{story.get('title')}》",
                 level="WARNING", project_id=story_id, removed=removed)
    return ok({"removed": removed}, "短故事已删除")


@router.post("/{story_id}/generate")
async def generate_short_story(story_id: str,
                               db: Database = Depends(get_db)):
    story = await _get_story(db, story_id)
    active = await _active_task(db, story_id)
    if active:
        return ok({"task": serialize(active), "created": False,
                   "story": ss.serialize_story(story)},
                  "已有活跃生成任务，已防重复入队")
    # 档位决策校验在入队前完成（先定档再策划）
    _resolve_target(story.get("target_tier"), story.get("target_words"))
    regenerate = story.get("status") in ("ready", "eliminated")
    resume = not regenerate and bool(
        story.get("outline") or story.get("content")
        or story.get("generation_segments"))
    # 断点检查点入队前先取，任务文档一次落库带 checkpoint，
    # worker 领到即带断点（旧流程入队后补写 checkpoint 有竞态窗口）
    prev_cp: dict = {}
    if resume:
        prev = await db.col("agent_tasks").find_one(
            {"project_id": story_id, "task_type": "write_short_story",
             "checkpoint": {"$exists": True}},
            sort=[("created_at", -1)])
        prev_cp = dict((prev or {}).get("checkpoint") or {})
        if prev_cp.get("stage") in (None, "done"):
            prev_cp = {}
        elif prev_cp.get("stage") in ("failed", "eliminated"):
            prev_cp = {**prev_cp, "stage":
                       "review" if prev_cp.get("current_content")
                       else "generating", "rework_count": 0}
    task_id = new_id("task_")
    updates = {"status": "queued", "error": None, "updated_at": now(),
               "active_task_id": task_id}
    if not resume:
        updates.update({"stage": "outline",
                        "progress": {"stage": "outline", "percent": 5,
                                     "segments_done": 0,
                                     "segments_total": 5}})
    if regenerate:
        updates.update({"outline": None, "setting_card": None,
                        "generation_segments": {}, "generation_key": None,
                        "elimination": None, "ready_at": None})
    # 原子认领故事（CAS 状态+updated_at）：并发 generate 只有一个胜出，
    # 胜者 active_task_id 预指向将插入的任务，worker fencing 天然匹配
    claim_q: dict = {"_id": story_id, "status": story.get("status")}
    if story.get("updated_at") is not None:
        claim_q["updated_at"] = story["updated_at"]
    claim = await db.col("short_stories").update_one(
        claim_q, {"$set": updates})
    if not claim.matched_count:
        active = await _active_task(db, story_id)
        if active:
            fresh = await _get_story(db, story_id)
            return ok({"task": serialize(active), "created": False,
                       "story": ss.serialize_story(fresh)},
                      "已有活跃生成任务，已防重复入队")
        raise HTTPException(status_code=409,
                            detail="短故事状态刚变化，请刷新后重试")
    settings = await db.get_settings()
    task = {
        "_id": task_id, "project_id": story_id,
        "task_type": "write_short_story", "status": "PENDING",
        "priority": 6, "payload": {"story_id": story_id},
        "checkpoint": prev_cp, "progress": 0, "attempts": 0,
        "max_attempts": 3, "rework_count": 0,
        "max_rework": int(settings.get("max_rework_rounds", 3) or 3),
        "max_rework_explicit": False, "execution_token": None,
        "paused": False, "cancel_requested": False, "locked_by": None,
        "lease_expires_at": None, "error": None, "result": None,
        "cost": 0.0, "tokens": 0,
        "idempotency_key": f"short-story:{task_id}",
        "parent_task_id": None, "agent": "orchestrator",
        "created_at": now(), "updated_at": now(),
        "started_at": None, "finished_at": None, "resume_count": 0,
    }
    try:
        await db.col("agent_tasks").insert_one(task)
    except DuplicateKeyError:
        # 活跃任务唯一索引兜底：回滚认领，返回胜者任务
        await db.col("short_stories").update_one(
            {"_id": story_id, "active_task_id": task_id},
            {"$set": {"active_task_id": None,
                      "status": story.get("status"),
                      "updated_at": now()}})
        active = await _active_task(db, story_id)
        if active:
            fresh = await _get_story(db, story_id)
            return ok({"task": serialize(active), "created": False,
                       "story": ss.serialize_story(fresh)},
                      "已有活跃生成任务，已防重复入队")
        raise HTTPException(status_code=409,
                            detail="生成任务入队冲突，请刷新后重试")
    await db.col("task_logs").insert_one({
        "_id": new_id("tlog_"), "task_id": task_id,
        "project_id": story_id, "from_status": None,
        "to_status": "PENDING", "reason": "创建任务：短故事生产",
        "created_at": now()})
    story = await _get_story(db, story_id)
    return ok({"task": serialize(task), "created": True,
               "story": ss.serialize_story(story)},
              "短故事生成任务已入队")


@router.post("/{story_id}/submission-status")
async def update_submission_status(story_id: str,
                                   payload: SubmissionStatusIn,
                                   db: Database = Depends(get_db)):
    story = await _get_story_recovered(db, story_id)
    status = payload.submission_status or story.get("submission_status") \
        or "not_submitted"
    if status not in ss.SUBMISSION_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="submission_status 只能是 not_submitted/submitted/"
                   "signed/rejected")
    actual = int(story.get("actual_words") or 0)
    if status in ("submitted", "signed"):
        if story.get("status") == "eliminated":
            raise HTTPException(
                status_code=400,
                detail="本稿已标记淘汰/不建议投稿，不可标已投稿/已签约；"
                       "请改稿重新生成达标后再投稿")
        if actual < ss.SIGNING_MIN_WORDS:
            raise HTTPException(
                status_code=400,
                detail=f"实际 {actual} 字，未达一般签约申请约6000字条件，"
                       "不可标已投稿/已签约（6000字不保证签约）")
    updates: dict = {"submission_status": status,
                     "submission_note": (payload.note or "").strip()[:1000],
                     "updated_at": now()}
    if status in ("submitted", "signed"):
        updates["submitted_at"] = story.get("submitted_at") or now()
        updates["submitted_version_number"] = \
            story.get("current_version_number")
        updates["submitted_word_count"] = actual
        updates["stage"] = "submitted" if status == "submitted" \
            else "data_review"
    elif status == "not_submitted":
        updates["submitted_at"] = None
        updates["submitted_version_number"] = None
        updates["stage"] = "submission_package" \
            if story.get("status") == "ready" else story.get("stage")
    elif status == "rejected":
        updates["stage"] = "data_review"
    if payload.metrics is not None:
        metrics = dict(story.get("submission_metrics") or {})
        for key in ("reads", "signed", "note"):
            value = getattr(payload.metrics, key)
            if value is not None:
                metrics[key] = value
        revenue = payload.metrics.revenue
        if revenue is None:
            revenue = payload.metrics.income
        if revenue is None:
            revenue = payload.metrics.earnings
        if revenue is not None:
            metrics["income"] = revenue
            metrics["revenue"] = revenue
        metrics["updated_at"] = now()
        updates["submission_metrics"] = metrics
        updates["stage"] = "data_review"
    history = list(story.get("submission_history") or [])
    history.append({"submission_status": status,
                    "note": updates["submission_note"],
                    "actual_words": actual,
                    "version_number": story.get("current_version_number"),
                    "metrics": (serialize(updates.get("submission_metrics"))
                                if payload.metrics is not None else None),
                    "at": now()})
    updates["submission_history"] = history[-50:]
    query = {"_id": story_id}
    if story.get("updated_at") is not None:
        query["updated_at"] = story["updated_at"]
    res = await db.col("short_stories").update_one(query, {"$set": updates})
    if not res.matched_count:
        raise HTTPException(status_code=409,
                            detail="短故事刚被更新，请刷新后重试")
    story = await _get_story(db, story_id)
    task = await _latest_task(db, story_id)
    return ok(ss.serialize_story(story, detail=True, task=task),
              "投稿状态已回填")


@router.get("/{story_id}/submission-package")
async def get_submission_package(story_id: str,
                                 db: Database = Depends(get_db)):
    story = await _get_story_recovered(db, story_id)
    return ok(ss.build_submission_package(story))
