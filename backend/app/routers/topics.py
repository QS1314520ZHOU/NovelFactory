"""模块B 选题：每轮 10 个候选、量化评分、前 3 名进入策划、采用选题创建/绑定项目。"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import toutiao as tt
from ..agents import adopt_topic, topic_agent
from ..attribution import ensure_attribution
from ..db import Database
from ..deps import get_db, ok
from ..utils import page_args, paged, serialize

router = APIRouter(prefix="/topics", tags=["topics"])


class GenerateIn(BaseModel):
    project_id: str | None = None
    market_report_id: str | None = None
    round: int = 1


class AdoptIn(BaseModel):
    project_id: str | None = None


class SelectIn(BaseModel):
    batch_id: str


@router.post("/generate")
async def generate_topics(payload: GenerateIn, db: Database = Depends(get_db)):
    report = None
    if payload.market_report_id:
        rep = await db.col("market_reports").find_one({"_id": payload.market_report_id})
        if not rep:
            raise HTTPException(status_code=404, detail="市场报告不存在")
        report = rep.get("report") or {k: rep.get(k) for k in ("title", "summary", "hot_genres", "reader_preferences",
                                                               "competition_analysis", "homogenization_risks", "confidence")}
    else:
        latest = await db.col("market_reports").find_one({}, sort=[("created_at", -1)])
        if latest:
            report = latest.get("report") or {k: latest.get(k) for k in ("title", "summary", "hot_genres",
                                                                         "reader_preferences", "competition_analysis", "confidence")}
    q = {"project_id": payload.project_id} if payload.project_id else {}
    avoid = [c["title"] async for c in db.col("topic_candidates").find(q, {"title": 1}).sort("created_at", -1).limit(30)]
    try:
        res = await topic_agent(db, project_id=payload.project_id, market_report=report, task_id=None,
                                round_no=payload.round, avoid_titles=avoid)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"选题生成失败：{str(e)[:200]}")
    from ..auto_create import maybe_auto_create
    await maybe_auto_create(db, [c["_id"] for c in res["candidates"]])
    await db.log("topic", f"第{payload.round}轮生成 {len(res['candidates'])} 个候选，选出前 3 名进入策划",
                 project_id=payload.project_id, batch_id=res["batch_id"])
    return ok({"batch_id": res["batch_id"], "candidates": serialize(res["candidates"]),
               "shortlisted": serialize(res["shortlisted"])}, "已生成 10 个候选方向并选出 3 个进入策划阶段")


@router.get("")
async def list_topics(page: int = 1, page_size: int = 12, status: str = "", project_id: str = "",
                      batch_id: str = "", search: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if status:
        q["status"] = status
    if project_id:
        q["project_id"] = project_id
    if batch_id:
        q["batch_id"] = batch_id
    if search:
        q["$or"] = [{"title": {"$regex": re.escape(search), "$options": "i"}}, {"genre": {"$regex": re.escape(search), "$options": "i"}}]
    total = await db.col("topic_candidates").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for c in db.col("topic_candidates").find(q).sort([("created_at", -1), ("ranking", 1)]).skip(skip).limit(limit):
        item = serialize(c)
        item["model_attribution"] = serialize(await ensure_attribution(
            db, c, agent="topic_selector", task_type="topic_selection"))
        items.append(item)
    batches = []
    pipeline = [
        {"$group": {
            "_id": "$batch_id",
            "count": {"$sum": 1},
            "created_at": {"$max": "$created_at"},
            "round": {"$first": "$round"},
            "shortlisted": {"$sum": {"$cond": [{"$in": ["$status", ["shortlisted", "adopted"]]}, 1, 0]}},
        }},
        {"$sort": {"created_at": -1}},
        {"$limit": 20},
    ]
    async for b in db.col("topic_candidates").aggregate(pipeline):
        batches.append({"batch_id": b["_id"], "count": b["count"], "created_at": b["created_at"],
                        "round": b.get("round"), "shortlisted": b.get("shortlisted", 0)})
    data = paged(items, total, page, page_size)
    data["batches"] = serialize(batches)
    return ok(data)


@router.post("/select")
async def select_shortlist(payload: SelectIn, db: Database = Depends(get_db)):
    cands = [c async for c in db.col("topic_candidates").find({"batch_id": payload.batch_id})]
    if not cands:
        raise HTTPException(status_code=404, detail="该批次不存在")
    import math as _math
    def _score(c):
        v = c.get("total_score")
        return float(v) if isinstance(v, (int, float)) \
            and not isinstance(v, bool) and _math.isfinite(float(v)) else -1.0
    cands.sort(key=_score, reverse=True)
    selected = []
    rank = 0
    for c in cands:
        if c.get("status") == "adopted":
            # 已采用绝不被重新选拔覆盖为 shortlisted/rejected
            selected.append(serialize(c))
            continue
        rank += 1
        status = "shortlisted" if rank <= 3 else "rejected"
        res = await db.col("topic_candidates").update_one(
            {"_id": c["_id"], "status": {"$ne": "adopted"}},
            {"$set": {"ranking": rank, "status": status}})
        if res.matched_count == 0:
            fresh = await db.col("topic_candidates").find_one({"_id": c["_id"]})
            selected.append(serialize(fresh or c))
        else:
            selected.append({**serialize(c), "ranking": rank, "status": status})
    shortlisted = [x for x in selected if x.get("status") == "shortlisted"][:3]
    return ok({"shortlisted": shortlisted, "batch_id": payload.batch_id}, "已按总分选出前 3 名进入策划阶段")


@router.get("/{topic_id}")
async def get_topic(topic_id: str, db: Database = Depends(get_db)):
    t = await db.col("topic_candidates").find_one({"_id": topic_id})
    if not t:
        raise HTTPException(status_code=404, detail="候选题材不存在")
    item = serialize(t)
    item["model_attribution"] = serialize(await ensure_attribution(
        db, t, agent="topic_selector", task_type="topic_selection"))
    return ok(item)


@router.post("/{topic_id}/adopt")
async def adopt(topic_id: str, payload: AdoptIn, db: Database = Depends(get_db)):
    cand = await db.col("topic_candidates").find_one({"_id": topic_id})
    if not cand:
        raise HTTPException(status_code=404, detail="候选题材不存在")
    if tt.is_hotspot_candidate(cand):
        # Qin 定版：新闻热点只写微头条/文章，不采用建长篇
        raise HTTPException(
            status_code=400,
            detail="新闻热点请到头条模块写微头条/文章，不能采用建长篇；"
                   "长篇/短故事只收小说题材选题")
    if cand.get("status") == "rejected":
        raise HTTPException(status_code=400, detail="该方向未进入前 3 名，不能直接采用；请重新选题或先将其选入策划")
    try:
        project = await adopt_topic(db, topic_id, payload.project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(project), "选题已采用，项目已更新")
