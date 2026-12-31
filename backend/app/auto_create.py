"""自动选题并创作：开关开启时，高分选题候选自动创建长篇/短故事并入队生产。

防失控：默认关闭；每轮上限 auto_create_max_per_run（默认1，不批量）；
最低分 auto_create_min_score（默认80）；全局费用上限已达时不创建；候选
原子认领防重复创建。关闭时绝不自动创建。

头条选题按类型分流（Qin 定版）：微头条观点/资讯解读只进头条模块，
绝不建短故事；短故事素材只落候选不自动生成（人工在选题池转入）；
长篇题材进长篇。非头条候选按可扩展性>=70 建长篇，否则建短故事生成。
"""
from __future__ import annotations

import math

from .agents import adopt_topic
from .db import Database
from .production import enqueue_task
from .utils import now


async def _budget_exhausted(db: Database, settings: dict) -> bool:
    limit = float(settings.get("global_cost_limit") or 0)
    if limit <= 0:
        return False
    agg = await db.col("model_usage").aggregate([
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
    spent = float(agg[0]["cost"]) if agg else 0.0
    if not math.isfinite(spent):
        return True  # 费用数据损坏时保守停自动创建
    return spent >= limit


_TOUTIAO_TITLE_TYPES = {"微头条观点": "micro_opinion",
                        "资讯解读": "news_analysis",
                        "短故事素材": "short_story_material",
                        "长篇题材": "long_novel_topic"}


def candidate_route(cand: dict) -> str:
    """选题分流：toutiao（只留头条）/short_candidate（只落候选）/
    long（长篇）/short（短故事生成）。"""
    ttype = cand.get("toutiao_type")
    if not ttype and cand.get("source") == "头条热点":
        title = str(cand.get("title") or "")
        for label, key in _TOUTIAO_TITLE_TYPES.items():
            if title.startswith(f"【{label}】"):
                ttype = key
                break
    if ttype in ("micro_opinion", "news_analysis"):
        return "toutiao"
    if ttype == "short_story_material":
        return "short_candidate"
    if ttype == "long_novel_topic":
        return "long"
    raw = (cand.get("scores") or {}).get("expandability")
    expandability = float(raw) if isinstance(raw, (int, float)) \
        and not isinstance(raw, bool) and math.isfinite(float(raw)) else 0.0
    return "long" if expandability >= 70 else "short"


def _valid_score(cand: dict, min_score: float) -> bool:
    """脏评分（NaN/字符串/bool）不自动创建：Mongo $gte 对字符串按类型序
    会误放行，必须在应用层按有限数值复核。"""
    v = cand.get("total_score")
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(float(v)) and float(v) >= min_score


async def _create_one(db: Database, cand: dict, route: str) -> dict:
    """执行创建（可重入续做）：长篇 adopt 幂等+入队幂等；短故事已有
    story 时只补入队生成，不重复建故事。"""
    if route == "long":
        project = await adopt_topic(db, cand["_id"])
        task, _ = await enqueue_task(
            db, project["_id"], "plan_novel", {}, priority=8,
            idempotency_key="plan_novel")
        await db.col("topic_candidates").update_one(
            {"_id": cand["_id"]},
            {"$set": {"auto_created_kind": "long", "auto_create_done": True,
                      "updated_at": now()},
             "$unset": {"auto_create_error": ""}})
        await db.log("topic",
                     f"自动选题并创作：高分候选《{cand.get('title')}》"
                     f"（{cand.get('total_score')}分）已创建长篇项目并入队策划",
                     project_id=project["_id"], candidate_id=cand["_id"])
        return {"kind": "long", "candidate_id": cand["_id"],
                "project_id": project["_id"], "task_id": task["_id"],
                "title": cand.get("title"), "score": cand.get("total_score")}
    from .routers.short_stories import (
        ShortStoryCreate, create_short_story, generate_short_story)
    story_id = cand.get("short_story_id")
    story = await db.col("short_stories").find_one({"_id": story_id}) \
        if story_id else None
    if not story:
        res = await create_short_story(
            ShortStoryCreate(topic_candidate_id=cand["_id"]), db)
        story = res["data"]
        story_id = story["id"]
        await db.col("short_stories").update_one(
            {"_id": story_id},
            {"$set": {"source": "auto_create", "auto_created": True,
                      "updated_at": now()}})
    gen = await generate_short_story(story_id, db)
    await db.col("topic_candidates").update_one(
        {"_id": cand["_id"]},
        {"$set": {"status": "adopted", "auto_created_kind": "short",
                  "auto_create_done": True, "updated_at": now()},
         "$unset": {"auto_create_error": ""}})
    await db.log("topic",
                 f"自动选题并创作：高分候选《{cand.get('title')}》"
                 f"（{cand.get('total_score')}分）已创建短故事并入队生成",
                 project_id=story_id, candidate_id=cand["_id"])
    return {"kind": "short", "candidate_id": cand["_id"],
            "story_id": story_id,
            "task_id": gen["data"]["task"]["id"],
            "title": cand.get("title"), "score": cand.get("total_score")}


async def maybe_auto_create(db: Database, candidate_ids: list[str] | None = None) -> list[dict]:
    settings = await db.get_settings()
    if not settings.get("auto_create_from_topics"):
        return []
    if await _budget_exhausted(db, settings):
        await db.log("topic", "自动选题并创作跳过：已达到全局费用上限", level="WARNING")
        return []
    min_score = float(settings.get("auto_create_min_score") or 80)
    if not math.isfinite(min_score):
        min_score = 80.0
    max_per_run = max(1, min(5, int(settings.get("auto_create_max_per_run") or 1)))
    created: list[dict] = []

    # 先续做部分成功（已认领、已建项目/故事但入队失败）：认领保留不释放，
    # 续做走幂等路径补齐，绝不重复创建、也不永久卡死。
    partial_q: dict = {"auto_create_claimed_at": {"$exists": True},
                       "auto_create_error": {"$exists": True},
                       "auto_create_done": {"$ne": True}}
    if candidate_ids:
        partial_q["_id"] = {"$in": candidate_ids}
    partials = [c async for c in db.col("topic_candidates").find(partial_q)
                .limit(max_per_run)]
    for cand in partials:
        if len(created) >= max_per_run:
            break
        route = cand.get("auto_created_kind") or candidate_route(cand)
        if route in ("toutiao", "short_candidate"):
            continue
        try:
            created.append(await _create_one(db, cand, route))
        except Exception as e:  # noqa: BLE001 - 保留认领下轮续做
            await db.col("topic_candidates").update_one(
                {"_id": cand["_id"]},
                {"$set": {"auto_create_error": str(e)[:300],
                          "updated_at": now()}})
            await db.log("topic",
                         f"自动选题并创作续做失败（《{cand.get('title')}》）：{str(e)[:200]}",
                         level="WARNING", candidate_id=cand["_id"])
    if len(created) >= max_per_run:
        return created

    q: dict = {
        "status": {"$in": ["candidate", "shortlisted"]},
        "total_score": {"$gte": min_score},
        "auto_create_claimed_at": {"$exists": False},
        "short_story_id": {"$exists": False},
    }
    if candidate_ids:
        q["_id"] = {"$in": candidate_ids}
    cands = [c async for c in db.col("topic_candidates").find(q)
             .sort("total_score", -1).limit(max_per_run * 3 + 30)]
    for cand in cands:
        if len(created) >= max_per_run:
            break
        if not _valid_score(cand, min_score):
            continue
        route = candidate_route(cand)
        if route in ("toutiao", "short_candidate"):
            await db.col("topic_candidates").update_one(
                {"_id": cand["_id"],
                 "status": {"$in": ["candidate", "shortlisted"]}},
                {"$set": {"routed_to": route, "updated_at": now()}})
            continue
        claimed = await db.col("topic_candidates").find_one_and_update(
            {"_id": cand["_id"], "auto_create_claimed_at": {"$exists": False},
             "status": {"$in": ["candidate", "shortlisted"]}},
            {"$set": {"auto_create_claimed_at": now(),
                      "auto_created_kind": route, "updated_at": now()}})
        if not claimed:
            continue
        try:
            created.append(await _create_one(db, cand, route))
        except Exception as e:  # noqa: BLE001
            fresh = await db.col("topic_candidates").find_one({"_id": cand["_id"]})
            progressed = bool(fresh and (fresh.get("project_id")
                                         or fresh.get("short_story_id")
                                         or fresh.get("status") == "adopted"))
            if progressed:
                # 部分成功：保留认领+记错误，下轮续做补齐（不释放防重复建）
                await db.col("topic_candidates").update_one(
                    {"_id": cand["_id"]},
                    {"$set": {"auto_create_error": str(e)[:300],
                              "updated_at": now()}})
            else:
                await db.col("topic_candidates").update_one(
                    {"_id": cand["_id"]},
                    {"$unset": {"auto_create_claimed_at": "",
                                "auto_created_kind": ""},
                     "$set": {"updated_at": now()}})
            await db.log("topic",
                         f"自动选题并创作失败（《{cand.get('title')}》）：{str(e)[:200]}",
                         level="WARNING", candidate_id=cand["_id"])
    return created
