"""头条创作 API：领域热度/来源/采集/热点选题/发布包。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import toutiao as tt
from ..db import Database
from ..deps import get_db, ok
from ..netguard import validate_http_url
from ..utils import now, serialize

router = APIRouter(prefix="/toutiao", tags=["toutiao"])


class SourceUpdate(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, max_length=60)
    url: str | None = Field(default=None, max_length=4096)
    domain: str | None = Field(default=None, max_length=20)


class FocusIn(BaseModel):
    domains: list[str] = Field(default_factory=list, max_length=8)


class TopicsIn(BaseModel):
    top_n: int = Field(default=5, ge=1, le=10)


class WorkIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    domain: str = "综合"
    work_type: str = "article"
    event_title: str = Field(default="", max_length=500)
    source_url: str = Field(default="", max_length=4096)
    facts: str = Field(default="", max_length=8000)


@router.get("/overview")
async def toutiao_overview(db: Database = Depends(get_db)):
    return ok(await tt.overview(db))


@router.post("/collect")
async def toutiao_collect(db: Database = Depends(get_db)):
    res = await tt.collect(db)
    return ok(res, "头条热点采集正在运行，请稍后刷新"
              if res.get("already_running") else "头条热点采集完成")


@router.put("/sources/{source_id}")
async def update_source(source_id: str, payload: SourceUpdate,
                        db: Database = Depends(get_db)):
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="没有要更新的内容")
    if "url" in updates:
        try:
            updates["url"] = validate_http_url(updates["url"],
                                               allow_empty=False)
        except ValueError as e:
            raise HTTPException(status_code=400,
                                detail=f"来源链接不合法：{e}")
    if "domain" in updates and updates["domain"] not in tt.DOMAINS:
        raise HTTPException(status_code=400, detail="领域不合法")
    updates["updated_at"] = now()
    res = await db.col("toutiao_sources").update_one(
        {"_id": source_id}, {"$set": updates})
    if not res.matched_count:
        raise HTTPException(status_code=404, detail="来源不存在")
    return ok(serialize(await db.col("toutiao_sources").find_one(
        {"_id": source_id})), "来源已更新")


@router.put("/focus")
async def save_focus(payload: FocusIn, db: Database = Depends(get_db)):
    domains = [d for d in payload.domains if d in tt.DOMAINS][:8]
    await db.set_setting("toutiao_focus_domains", domains)
    return ok({"focus_domains": domains}, "关注领域已保存（热度权重加倍）")


@router.post("/topics")
async def toutiao_topics(payload: TopicsIn, db: Database = Depends(get_db)):
    return ok(await tt.generate_topics(db, top_n=payload.top_n),
              "热点选题已落入选题池")


@router.post("/works")
async def create_work(payload: WorkIn, db: Database = Depends(get_db)):
    try:
        work = await tt.create_work(
            db, title=payload.title, domain=payload.domain,
            work_type=payload.work_type, event_title=payload.event_title,
            source_url=payload.source_url, facts=payload.facts)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(work, "发布包已生成" if work["status"] == "ready"
              else "发布包被拦截：" + "；".join(work.get("blocked_reasons") or ["请补来源事实后重试"]))
