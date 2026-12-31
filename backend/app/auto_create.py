"""自动选题并创作：开关开启时，高分选题候选自动创建长篇/短故事并入队生产。

防失控：默认关闭；每轮上限 auto_create_max_per_run（默认1，不批量）；
最低分 auto_create_min_score（默认80）；全局费用上限已达时不创建；候选
原子认领防重复创建。关闭时绝不自动创建。

头条选题按类型分流（Qin 定版）：微头条观点/资讯解读只进头条模块，
绝不建短故事；短故事素材只落候选不自动生成（人工在选题池转入）；
长篇题材进长篇。非头条候选按可扩展性>=70 建长篇，否则建短故事生成。
"""
from __future__ import annotations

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
    expandability = float((cand.get("scores") or {}).get("expandability") or 0)
    return "long" if expandability >= 70 else "short"


async def maybe_auto_create(db: Database, candidate_ids: list[str] | None = None) -> list[dict]:
    settings = await db.get_settings()
    if not settings.get("auto_create_from_topics"):
        return []
    if await _budget_exhausted(db, settings):
        await db.log("topic", "自动选题并创作跳过：已达到全局费用上限", level="WARNING")
        return []
    min_score = float(settings.get("auto_create_min_score") or 80)
    max_per_run = max(1, min(5, int(settings.get("auto_create_max_per_run") or 1)))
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
    created: list[dict] = []
    for cand in cands:
        if len(created) >= max_per_run:
            break
        route = candidate_route(cand)
        if route in ("toutiao", "short_candidate"):
            # 头条分流：微头条/资讯只留头条模块，短素材只落候选；
            # 不建短故事、不入队生成、不占用每轮创建上限
            await db.col("topic_candidates").update_one(
                {"_id": cand["_id"]},
                {"$set": {"routed_to": route, "updated_at": now()}})
            continue
        if cand.get("project_id") and cand.get("status") == "adopted":
            continue
        claimed = await db.col("topic_candidates").find_one_and_update(
            {"_id": cand["_id"], "auto_create_claimed_at": {"$exists": False}},
            {"$set": {"auto_create_claimed_at": now(), "updated_at": now()}})
        if not claimed:
            continue
        try:
            if route == "long":
                project = await adopt_topic(db, cand["_id"])
                task, _ = await enqueue_task(
                    db, project["_id"], "plan_novel", {}, priority=8,
                    idempotency_key="plan_novel")
                await db.col("topic_candidates").update_one(
                    {"_id": cand["_id"]},
                    {"$set": {"auto_created_kind": "long", "updated_at": now()}})
                created.append({"kind": "long", "candidate_id": cand["_id"],
                                "project_id": project["_id"], "task_id": task["_id"],
                                "title": cand.get("title"), "score": cand.get("total_score")})
                await db.log("topic",
                             f"自动选题并创作：高分候选《{cand.get('title')}》"
                             f"（{cand.get('total_score')}分）已创建长篇项目并入队策划",
                             project_id=project["_id"], candidate_id=cand["_id"])
            else:
                from .routers.short_stories import (
                    ShortStoryCreate, create_short_story, generate_short_story)
                res = await create_short_story(
                    ShortStoryCreate(topic_candidate_id=cand["_id"]), db)
                story = res["data"]
                await db.col("short_stories").update_one(
                    {"_id": story["id"]},
                    {"$set": {"source": "auto_create", "auto_created": True,
                              "updated_at": now()}})
                gen = await generate_short_story(story["id"], db)
                await db.col("topic_candidates").update_one(
                    {"_id": cand["_id"]},
                    {"$set": {"status": "adopted", "auto_created_kind": "short",
                              "updated_at": now()}})
                created.append({"kind": "short", "candidate_id": cand["_id"],
                                "story_id": story["id"],
                                "task_id": gen["data"]["task"]["id"],
                                "title": cand.get("title"), "score": cand.get("total_score")})
                await db.log("topic",
                             f"自动选题并创作：高分候选《{cand.get('title')}》"
                             f"（{cand.get('total_score')}分）已创建短故事并入队生成",
                             project_id=story["id"], candidate_id=cand["_id"])
        except Exception as e:  # noqa: BLE001 - 单候选失败不打死调用方，释放认领可重试
            await db.col("topic_candidates").update_one(
                {"_id": cand["_id"]},
                {"$unset": {"auto_create_claimed_at": ""},
                 "$set": {"updated_at": now()}})
            await db.log("topic",
                         f"自动选题并创作失败（《{cand.get('title')}》）：{str(e)[:200]}",
                         level="WARNING", candidate_id=cand["_id"])
    return created
