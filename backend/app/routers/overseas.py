"""海外模块 API：市场排行/套路映射/作品改编/英文生成/发布包/复盘。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import overseas as ov
from ..db import Database
from ..deps import get_db, ok
from ..netguard import validate_http_url
from ..utils import now, serialize

router = APIRouter(prefix="/overseas", tags=["overseas"])


class SourceUpdate(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, max_length=60)
    url: str | None = Field(default=None, max_length=500)


class WorkIn(BaseModel):
    trope_key: str = Field(min_length=1, max_length=60)
    platform: str = "KDP"
    source_type: str = "original"
    source_id: str = Field(default="", max_length=80)
    premise_cn: str = Field(default="", max_length=2000)
    rating: str = "steamy"
    target_chapters: int = Field(default=60, ge=1, le=500)
    chapter_words: int = Field(default=1500, ge=500, le=5000)


class ChapterIn(BaseModel):
    chapter_number: int = Field(ge=1, le=1000)


class PerformanceIn(BaseModel):
    date: str = Field(min_length=4, max_length=20)
    sales: int = Field(default=0, ge=0)
    reads: int = Field(default=0, ge=0)
    revenue_usd: float = Field(default=0.0, ge=0)


@router.get("/overview")
async def overseas_overview(db: Database = Depends(get_db)):
    return ok(await ov.overview(db))


@router.post("/collect")
async def overseas_collect(db: Database = Depends(get_db)):
    res = await ov.collect(db)
    return ok(res, "海外榜单采集正在运行，请稍后刷新"
              if res.get("already_running") else "海外榜单采集完成")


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
                                detail=f"来源 URL 不合法：{e}")
    updates["updated_at"] = now()
    res = await db.col("overseas_sources").update_one(
        {"_id": source_id}, {"$set": updates})
    if not res.matched_count:
        raise HTTPException(status_code=404, detail="来源不存在")
    return ok(serialize(await db.col("overseas_sources").find_one(
        {"_id": source_id})), "来源已更新")


@router.get("/mapping")
async def overseas_mapping(db: Database = Depends(get_db)):
    data = await ov.overview(db)
    return ok({"mapping": data["mapping"], "trope_heat": data["trope_heat"]})


@router.post("/works")
async def create_work(payload: WorkIn, db: Database = Depends(get_db)):
    try:
        work = await ov.create_work(db, **payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(work, "海外作品大纲已生成（本地化再创作，非直译）")


@router.get("/works/{work_id}")
async def get_work(work_id: str, db: Database = Depends(get_db)):
    work = await db.col("overseas_works").find_one({"_id": work_id})
    if not work:
        raise HTTPException(status_code=404, detail="海外作品不存在")
    return ok(serialize({**work, **ov.work_display_state(work)}))


@router.post("/works/{work_id}/summary-cn")
async def generate_summary_cn(work_id: str,
                              db: Database = Depends(get_db)):
    try:
        work = await ov.generate_summary_cn(db, work_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(work, "中文梗概已生成")


@router.delete("/works/{work_id}")
async def delete_work(work_id: str, db: Database = Depends(get_db)):
    res = await db.col("overseas_works").delete_one({"_id": work_id})
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="海外作品不存在")
    return ok({"deleted": True}, "海外作品已删除")


@router.post("/works/{work_id}/chapters")
async def generate_chapter(work_id: str, payload: ChapterIn,
                           db: Database = Depends(get_db)):
    try:
        chapter = await ov.generate_chapter(
            db, work_id, chapter_number=payload.chapter_number)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(chapter, "英文正文章节已生成并完成审稿")


@router.get("/works/{work_id}/package")
async def publish_package(work_id: str, db: Database = Depends(get_db)):
    work = await db.col("overseas_works").find_one({"_id": work_id})
    if not work:
        raise HTTPException(status_code=404, detail="海外作品不存在")
    return ok(ov.build_publish_package(work))


@router.post("/works/{work_id}/performance")
async def record_performance(work_id: str, payload: PerformanceIn,
                             db: Database = Depends(get_db)):
    from ..feedback import _date_str
    try:
        payload.date = _date_str(payload.date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        entry = await ov.record_performance(db, work_id,
                                            **payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(entry, "复盘数据已回填")
