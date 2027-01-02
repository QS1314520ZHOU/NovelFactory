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
from .. import toutiao as tt
from ..attribution import ensure_attribution, model_summary
from ..db import Database, DuplicateKeyError
from ..deps import get_db, ok
from ..utils import (count_cjk_words, new_id, now, page_args, paged,
                     serialize, shingle_hashes)

router = APIRouter(prefix="/short-stories", tags=["short-stories"])
ACTIVE_TASK_STATUSES = ["PENDING", "RUNNING", "REVIEWING", "REVISING"]
# Qin 定版：新闻热点只写微头条/文章，短故事只收小说市场/题材选题
HOTSPOT_BLOCK_DETAIL = ("新闻热点请到头条模块写微头条/文章，"
                        "短故事只收小说题材选题")
HOTSPOT_MIGRATE_DETAIL = ("这篇是新闻热点误建的短故事，不能再生成/返工续产；"
                          "请用「清理头条误建」迁移到头条模块写微头条/文章")


async def _pass_score(db: Database) -> float:
    """现行配置投稿线（与恢复/返工同源），序列化/投稿包/回填共用。"""
    settings = await db.get_settings()
    return float(settings.get("short_story_pass_score",
                              ss.SHORT_STORY_PASS_SCORE))


async def _is_hotspot_story(db: Database, story: dict) -> bool:
    """存量热点误建判定：标题/快照信号，或关联候选为热点候选。"""
    if ss.is_hotspot_miscreated(story):
        return True
    cand_id = story.get("topic_candidate_id")
    if cand_id:
        cand = await db.col("topic_candidates").find_one({"_id": cand_id})
        if tt.is_hotspot_candidate(cand):
            return True
    return False


async def _ensure_not_hotspot(db: Database, story: dict) -> None:
    if await _is_hotspot_story(db, story):
        raise HTTPException(status_code=400,
                            detail=HOTSPOT_MIGRATE_DETAIL)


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
    # 本页存量稿惰性复核（eliminated/failed 门禁全过恢复 ready、
    # ready 淘汰记录残留清除；需正文/审查数据，单独取全文复核+诊断，
    # serialize 时再剔 content/reviews 返回）；状态变化的从对应筛选
    # 总数中扣除，刷新后分页自然修正
    for i, row in enumerate(rows):
        if row.get("status") in ("eliminated", "failed") or (
                row.get("status") == "ready" and row.get("elimination")):
            full = await db.col("short_stories").find_one({"_id": row["_id"]})
            if full:
                out = await ss.recover_eliminated_story(db, full)
                # 保留 content/reviews 供 serialize 复核诊断（序列化时
                # 剔除不返回），分段/指纹不进列表响应
                rows[i] = {k: v for k, v in out.items()
                           if k not in ("generation_segments",
                                        "shingle_hashes")}
                if status and out.get("status") != status:
                    total = max(0, total - 1)
    pass_score = await _pass_score(db)
    cand_ids = [r["topic_candidate_id"] for r in rows
                if r.get("topic_candidate_id")]
    hotspot_cands = set()
    if cand_ids:
        hotspot_cands = {
            c["_id"] async for c in db.col("topic_candidates").find(
                {"_id": {"$in": cand_ids}})
            if tt.is_hotspot_candidate(c)}
    items = [ss.serialize_story(
        r, pass_score=pass_score,
        hotspot_miscreated=ss.is_hotspot_miscreated(r)
        or r.get("topic_candidate_id") in hotspot_cands) for r in rows]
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
    # 硬拦热点：标题带热点类型前缀（手动填也拦）
    if tt.hotspot_title_type(title):
        raise HTTPException(status_code=400, detail=HOTSPOT_BLOCK_DETAIL)
    if payload.topic_candidate_id:
        cand = await db.col("topic_candidates").find_one(
            {"_id": payload.topic_candidate_id})
        if not cand:
            raise HTTPException(status_code=404, detail="市场选题候选不存在")
        # 硬拦热点候选（含存量短故事素材/长篇题材）：只留头条模块
        if tt.is_hotspot_candidate(cand):
            raise HTTPException(status_code=400,
                                detail=HOTSPOT_BLOCK_DETAIL)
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
    return ok(ss.serialize_story(doc, detail=True,
                                 pass_score=await _pass_score(db)),
              "短故事已创建")



async def _miscreated_toutiao_stories(db: Database) -> list[dict]:
    """存量误建短故事：新闻热点被建成短故事且未投稿（含已淘汰/失败稿）。

    识别（任一信号）：标题带热点类型前缀、关联候选为热点候选、
    topic_snapshot 来源/标题为热点。已投稿/已签约绝不进清单。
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
    migrated = {w["migrated_from_story_id"] async for w in
                db.col("toutiao_works").find(
                    {"migrated_from_story_id": {"$exists": True}},
                    {"migrated_from_story_id": 1})}
    out = []
    for s in rows:
        cand = cands.get(s.get("topic_candidate_id")) or {}
        snap = s.get("topic_snapshot") or {}
        title_type = tt.hotspot_title_type(s.get("title"))
        reason = ""
        if tt.is_hotspot_candidate(cand):
            reason = "新闻热点选题误建短故事"
        elif tt.is_hotspot_candidate(snap):
            reason = "新闻热点选题误建短故事"
        elif title_type:
            reason = "标题带热点选题类型前缀"
        if not reason:
            continue
        toutiao_type = (cand.get("toutiao_type") or title_type
                        or tt.hotspot_title_type(snap.get("title")) or "")
        out.append({
            "id": s["_id"], "title": s.get("title") or "",
            "status": s.get("status") or "",
            "submission_status": s.get("submission_status") or "not_submitted",
            "toutiao_type": toutiao_type,
            "work_type": "micro" if toutiao_type == "micro_opinion"
                         else "article",
            "migrated": s["_id"] in migrated,
            "reason": reason,
            "created_at": serialize(s.get("created_at"))})
    return out


async def _migrate_story_to_toutiao(db: Database, story: dict) -> dict:
    """误建稿迁到头条模块：建 toutiao_works 作品（幂等），原稿归档不删。

    work_type：微头条观点→micro，其余→article；标题去热点前缀，
    event_title 为去前缀标题；正文用现有正文截断，无正文用梗概；
    合规 check 通过且有正文→ready，否则 draft（合规未过不给可复制正文）。
    作品 _id 由原稿 id 确定性生成，重复迁移不重复建。
    """
    sid = story["_id"]
    existing = await db.col("toutiao_works").find_one(
        {"migrated_from_story_id": sid})
    if existing:
        return existing
    cand = {}
    if story.get("topic_candidate_id"):
        cand = await db.col("topic_candidates").find_one(
            {"_id": story["topic_candidate_id"]}) or {}
    snap = story.get("topic_snapshot") or {}
    type_key, clean_title = tt.strip_hotspot_title(story.get("title"))
    type_key = cand.get("toutiao_type") or type_key \
        or tt.hotspot_title_type(snap.get("title"))
    if not clean_title:
        _, clean_title = tt.strip_hotspot_title(
            cand.get("title") or snap.get("title") or "热点事件")
    work_type = "micro" if type_key == "micro_opinion" else "article"
    body = str(story.get("content") or "").strip()
    if not body:
        # 正文只在版本里时回退取版本正文，不拿梗概冒充正文迁移
        version_doc = await ss.fetch_version_content(db, story)
        if version_doc:
            body = str(version_doc.get("content") or "").strip()
    if not body:
        body = str(story.get("synopsis") or story.get("premise")
                   or cand.get("premise") or "").strip()
    body = body[:1500 if work_type == "micro" else 6000]
    titles = [clean_title[:60]]
    alt = f"{clean_title}，到底怎么回事？"[:60]
    if alt not in titles:
        titles.append(alt)
    compliance = tt.compliance_check(body + " ".join(titles))
    domain = cand.get("genre") if cand.get("genre") in tt.DOMAINS \
        else (story.get("genre") if story.get("genre") in tt.DOMAINS
              else "综合")
    evidence = cand.get("evidence") if isinstance(
        cand.get("evidence"), dict) else {}
    source_url = evidence.get("source_url") or ""
    doc = {
        "_id": f"ttwork_mig_{sid}", "title": clean_title[:80],
        "domain": domain, "work_type": work_type,
        "event_title": clean_title[:500],
        "status": "ready" if compliance["passed"] and body else "draft",
        "package": {
            "titles": titles,
            "body": body if compliance["passed"] else "",
            "image_tips": ["配图建议：使用自有或已授权图片，避免盗用新闻原图",
                           "封面大字不超过两行，突出事件关键词"],
            "source_note": (
                f"由短故事误建迁移：原短故事《{story.get('title') or ''}》"
                "已归档（未删除），新闻热点改写微头条/文章；"
                + (f"热点来源：{source_url}；" if source_url else "")
                + "发布前核对事实与来源，以官方通报为准。"),
            "fact_check_note": compliance["note"],
            "publish_checklist": ["核对事实与来源", "配图版权确认",
                                  "人工在头条后台发布", "发布后回填数据复盘"],
        },
        "compliance": compliance,
        "migrated_from_story_id": sid,
        "migrated_from_candidate_id": story.get("topic_candidate_id"),
        "created_at": now(), "updated_at": now(),
    }
    try:
        await db.col("toutiao_works").insert_one(doc)
    except DuplicateKeyError:
        existing = await db.col("toutiao_works").find_one(
            {"migrated_from_story_id": sid})
        if existing:
            return existing
        raise
    return doc


class CleanupIn(BaseModel):
    story_ids: list[str] = Field(default_factory=list, max_length=200)
    action: str = "delete"  # delete | archive | migrate_toutiao
    confirm: bool = False


@router.get("/auto-created-toutiao")
async def list_miscreated_toutiao(db: Database = Depends(get_db)):
    """存量误建清理清单（删除前确认清单，未投稿才可清理）。"""
    items = await _miscreated_toutiao_stories(db)
    return ok({"items": items, "count": len(items)})


@router.post("/auto-created-toutiao/cleanup")
async def cleanup_miscreated_toutiao(payload: CleanupIn,
                                     db: Database = Depends(get_db)):
    """批量处理误建短故事：须 confirm 且只处理清单内未投稿稿。

    delete 删除 / archive 归档 / migrate_toutiao 迁到头条模块
    （建微头条/文章作品，原稿归档不删，候选解除关联并标
    routed_to=toutiao，幂等不重复建）。生成中的先取消任务；
    已投稿/已签约一律跳过不迁不删。
    """
    if not payload.confirm:
        raise HTTPException(status_code=400,
                            detail="批量清理须先看清单并确认")
    if payload.action not in ("delete", "archive", "migrate_toutiao"):
        raise HTTPException(
            status_code=400,
            detail="处理方式只能是删除、归档或迁移到头条")
    eligible = {i["id"]: i for i in await _miscreated_toutiao_stories(db)}
    done, skipped, migrated = [], [], []
    for sid in payload.story_ids:
        if sid not in eligible:
            # 幂等：已迁移过的（原稿已归档不在清单内）不重复建作品
            if payload.action == "migrate_toutiao":
                existing = await db.col("toutiao_works").find_one(
                    {"migrated_from_story_id": sid})
                if existing:
                    done.append(sid)
                    migrated.append({"story_id": sid,
                                     "work_id": existing["_id"],
                                     "work_type": existing.get("work_type")})
                    continue
            skipped.append(sid)
            continue
        story = await db.col("short_stories").find_one({"_id": sid})
        if not story or story.get("submission_status") in (
                "submitted", "signed"):
            skipped.append(sid)
            continue
        work = None
        if payload.action == "migrate_toutiao":
            # 先建头条作品再归档原稿：中途失败原稿还在清单可重试，
            # 重试靠 migrated_from_story_id 查重不重复建
            work = await _migrate_story_to_toutiao(db, story)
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
                 "$set": {"status": "candidate", "routed_to": "toutiao",
                          "updated_at": now()}})
        elif payload.action in ("migrate_toutiao", "archive"):
            # 候选解除短故事关联并标记只留头条（按 short_story_id 与
            # 故事记录的候选 id 双路更新，防关联字段不一致漏解）；
            # 归档同样解关联，避免候选仍挂在已归档误建稿上
            cand_ids = {story.get("topic_candidate_id")} - {None}
            await db.col("topic_candidates").update_many(
                {"$or": [{"short_story_id": sid},
                         {"_id": {"$in": list(cand_ids)},
                          "short_story_id": {"$exists": False}}]},
                {"$unset": {"short_story_id": "", "short_story_at": ""},
                 "$set": {"routed_to": "toutiao", "updated_at": now()}})
            if payload.action == "migrate_toutiao":
                migrated.append({"story_id": sid, "work_id": work["_id"],
                                 "work_type": work.get("work_type")})
        done.append(sid)
    action_label = {"delete": "删除", "archive": "归档",
                    "migrate_toutiao": "迁移到头条"}[payload.action]
    await db.log("short_story",
                 f"批量{action_label}新闻热点误建短故事 {len(done)} 篇",
                 level="WARNING")
    return ok({"done": done, "skipped": skipped, "migrated": migrated,
               "action": payload.action},
              "已迁移到头条模块，原稿已归档"
              if payload.action == "migrate_toutiao" else "清理完成")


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
    data = ss.serialize_story(
        story, detail=True, task=task, versions=versions,
        pass_score=await _pass_score(db),
        hotspot_miscreated=await _is_hotspot_story(db, story))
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
        return ok(ss.serialize_story(story, detail=True,
                                     pass_score=await _pass_score(db)),
                  "无变更")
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
        raise HTTPException(status_code=400, detail="标题不能为空")
    if "title" in clean and tt.hotspot_title_type(clean["title"]):
        raise HTTPException(status_code=400, detail=HOTSPOT_BLOCK_DETAIL)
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
    return ok(ss.serialize_story(
        story, detail=True, task=task,
        pass_score=await _pass_score(db),
        hotspot_miscreated=await _is_hotspot_story(db, story)),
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
    await _ensure_not_hotspot(db, story)
    active = await _active_task(db, story_id)
    if active:
        return ok({"task": serialize(active), "created": False,
                   "story": ss.serialize_story(story, pass_score=await _pass_score(db))},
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
                       "story": ss.serialize_story(fresh, pass_score=await _pass_score(db))},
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
                       "story": ss.serialize_story(fresh, pass_score=await _pass_score(db))},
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
               "story": ss.serialize_story(story, pass_score=await _pass_score(db))},
              "短故事生成任务已入队")


@router.post("/{story_id}/rework")
async def rework_short_story(story_id: str,
                             db: Database = Depends(get_db)):
    """一键返工：仅 eliminated/failed 且有正文，保留大纲/设定卡/正文，
    以淘汰原因+最新审查问题为 pending_issues 入队 revising 任务，
    不清 outline、不从头生成（与 generate 重新生成区分）。"""
    story = await _get_story(db, story_id)
    await _ensure_not_hotspot(db, story)
    active = await _active_task(db, story_id)
    if active:
        return ok({"task": serialize(active), "created": False,
                   "story": ss.serialize_story(story, pass_score=await _pass_score(db))},
                  "已有活跃生成任务，已防重复入队")
    if story.get("status") not in ("eliminated", "failed"):
        raise HTTPException(
            status_code=400,
            detail="只有已淘汰或生成失败的短故事可以一键返工")
    _resolve_target(story.get("target_tier"), story.get("target_words"))
    content = str(story.get("content") or "")
    version_doc = None
    if not content.strip():
        version_doc = await ss.fetch_version_content(db, story)
        if version_doc:
            content = str(version_doc.get("content") or "")
    if not content.strip():
        raise HTTPException(
            status_code=400,
            detail="这篇还没有正文，无法保留正文返工，请先点生成")
    settings = await db.get_settings()
    pass_score = float(settings.get("short_story_pass_score",
                                    ss.SHORT_STORY_PASS_SCORE))
    pending_issues = ss.build_rework_issues(
        story, pass_score=pass_score, content=content)
    candidate = ss.build_rework_candidate(
        story, pending_issues, pass_score=pass_score, content=content,
        version_doc=version_doc)
    if version_doc is None:
        # 当前稿版本未落库时补落基线版本：返工新版本取下一号，
        # 选优候选不被同号新稿顶掉，原稿不丢失
        existing = await db.col("short_story_versions").find_one(
            {"story_id": story_id,
             "version_number": candidate["version_number"]})
        if existing and str(existing.get("content") or "").strip():
            version_doc = existing
            candidate["version_id"] = existing["_id"]
        elif not existing:
            version_doc = {
                "_id": new_id("sver_"), "story_id": story_id,
                "version_number": candidate["version_number"],
                "title": story.get("title") or "", "content": content,
                "word_count": count_cjk_words(content),
                "source": "rework_base", "task_id": None,
                "created_at": now(),
                "shingle_hashes": shingle_hashes(content)}
            try:
                await db.col("short_story_versions").insert_one(version_doc)
                candidate["version_id"] = version_doc["_id"]
            except DuplicateKeyError:
                version_doc = await db.col(
                    "short_story_versions").find_one(
                    {"story_id": story_id,
                     "version_number": candidate["version_number"]})
                if version_doc:
                    candidate["version_id"] = version_doc["_id"]
    round_no = ss.historical_max_round(story)
    prev_task = await _latest_task(db, story_id)
    prev_round = ((prev_task or {}).get("checkpoint") or {}).get("round")
    if isinstance(prev_round, (int, float)):
        round_no = max(round_no, int(prev_round))
    checkpoint = {
        "stage": "revising",
        "outline": story.get("outline"),
        "setting_card": story.get("setting_card"),
        "current_content": content,
        "current_title": story.get("title"),
        "current_version_id": candidate["version_id"],
        "current_version_number": candidate["version_number"],
        "pending_issues": pending_issues,
        "rework_count": 0,
        "round": round_no,
        "review_candidates": [candidate],
        "near_line_polish_done": False,
        "revision": {},
        "segments": {},
    }
    task_id = new_id("task_")
    updates = {
        "status": "queued", "stage": "revising", "error": None,
        "elimination": None, "ready_at": None,
        "active_task_id": task_id, "content": content,
        "progress": {"stage": "revising", "percent": 60,
                     "message": "一键返工：保留原正文与大纲，按淘汰原因返工",
                     "segments_done": 0, "segments_total": 5},
        "updated_at": now(),
    }
    if version_doc:
        updates["current_version_id"] = version_doc["_id"]
        if isinstance(version_doc.get("version_number"), (int, float)):
            updates["current_version_number"] = int(
                version_doc["version_number"])
    if not story.get("actual_words"):
        updates["actual_words"] = count_cjk_words(content)
    # 原子认领故事（CAS 状态+updated_at）：并发 rework/generate 只有
    # 一个胜出，胜者 active_task_id 预指向将插入的任务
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
                       "story": ss.serialize_story(fresh, pass_score=await _pass_score(db))},
                      "已有活跃生成任务，已防重复入队")
        raise HTTPException(status_code=409,
                            detail="短故事状态刚变化，请刷新后重试")
    task = {
        "_id": task_id, "project_id": story_id,
        "task_type": "write_short_story", "status": "PENDING",
        "priority": 6, "payload": {"story_id": story_id},
        "checkpoint": checkpoint, "progress": 0, "attempts": 0,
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
                      "stage": story.get("stage"),
                      "elimination": story.get("elimination"),
                      "error": story.get("error"),
                      "ready_at": story.get("ready_at"),
                      "updated_at": now()}})
        active = await _active_task(db, story_id)
        if active:
            fresh = await _get_story(db, story_id)
            return ok({"task": serialize(active), "created": False,
                       "story": ss.serialize_story(fresh, pass_score=await _pass_score(db))},
                      "已有活跃生成任务，已防重复入队")
        raise HTTPException(status_code=409,
                            detail="返工任务入队冲突，请刷新后重试")
    await db.col("task_logs").insert_one({
        "_id": new_id("tlog_"), "task_id": task_id,
        "project_id": story_id, "from_status": None,
        "to_status": "PENDING",
        "reason": "创建任务：短故事一键返工（保留正文与大纲）",
        "created_at": now()})
    story = await _get_story(db, story_id)
    return ok({"task": serialize(task), "created": True,
               "story": ss.serialize_story(story, pass_score=await _pass_score(db))},
              "短故事返工任务已入队（保留原正文与大纲）")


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
            detail="投稿状态只能是未投稿/已投稿/已签约/已拒稿")
    actual = int(story.get("actual_words") or 0)
    # 标已投稿/已签约必须门禁全过（含合规）：草稿/失败/淘汰/已生成
    # 但门禁未过一律拦。已是该状态时只回填数据不重复拦截。
    if status in ("submitted", "signed") \
            and story.get("submission_status") != status:
        if actual < ss.SIGNING_MIN_WORDS:
            raise HTTPException(
                status_code=400,
                detail=f"实际 {actual} 字，未达一般签约申请约6000字条件，"
                       "不可标已投稿/已签约（6000字不保证签约）")
        content = str(story.get("content") or "")
        if not content.strip():
            version_doc = await ss.fetch_version_content(db, story)
            if version_doc:
                content = str(version_doc.get("content") or "")
        assessment = ss.gate_assessment(
            story, pass_score=await _pass_score(db),
            content=content or None, require_content=True)
        if story.get("status") != "ready" or not assessment["passed"]:
            reasons = "；".join(assessment["blocking_reasons"])
            raise HTTPException(
                status_code=400,
                detail="本稿未达可投稿状态，不可标已投稿/已签约"
                       "（当前状态「"
                       + ("已生成待复核" if story.get("status") == "ready"
                          else ss.STATUS_LABELS.get(
                              story.get("status"), "未完成"))
                       + "」"
                       + (f"；阻断原因：{reasons}" if reasons else "")
                       + "）；请先返工或重新生成，门禁全过后再投稿")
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
    return ok(ss.serialize_story(
        story, detail=True, task=task,
        pass_score=await _pass_score(db),
        hotspot_miscreated=await _is_hotspot_story(db, story)),
        "投稿状态已回填")


@router.get("/{story_id}/submission-package")
async def get_submission_package(story_id: str,
                                 db: Database = Depends(get_db)):
    story = await _get_story_recovered(db, story_id)
    return ok(ss.build_submission_package(
        story, pass_score=await _pass_score(db)))
