"""真实数据闭环 API：回填/导入预览确认/校准分析/权重与阈值反哺。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import feedback as fb
from ..db import Database
from ..deps import get_db, ok
from ..utils import serialize

router = APIRouter(prefix="/feedback", tags=["feedback"])


class SnapshotIn(BaseModel):
    work_type: str
    work_id: str = ""
    title: str = ""
    genre: str = ""
    platform: str = ""
    date: str = ""
    published_at: str = ""
    reads: float | None = Field(default=None, ge=0)
    completion_rate: float | None = None
    follow_rate: float | None = None
    signed_status: str = ""
    revenue: float | None = Field(default=None, ge=0)
    currency: str = "CNY"
    review_score: float | None = None
    model_name: str = ""
    cost: float | None = Field(default=None, ge=0)
    note: str = ""


class ImportPreviewIn(BaseModel):
    text: str = Field(min_length=1, max_length=2_000_000)


class ImportConfirmIn(BaseModel):
    rows: list[dict] = Field(min_length=1, max_length=5000)
    confirm_overwrite: bool = False


class ThresholdConfirmIn(BaseModel):
    setting_key: str
    value: float


@router.get("/works")
async def feedback_works(db: Database = Depends(get_db)):
    return ok({"works": await fb.list_works(db),
               "work_types": fb.WORK_TYPES})


@router.get("/overview")
async def feedback_overview(db: Database = Depends(get_db)):
    records = await fb.collect_records(db)
    settings = await db.get_settings()
    data = fb.analyze(records, settings)
    data["genre_weights"] = await fb.current_genre_weights(db)
    adjustments = [serialize(a) async for a in db.col("feedback_adjustments")
                   .find({}).sort("created_at", -1).limit(50)]
    data["adjustments"] = adjustments
    snapshots = [serialize(s) async for s in db.col("performance_snapshots")
                 .find({}).sort("date", -1).limit(100)]
    data["snapshots"] = snapshots
    return ok(data)


@router.post("/snapshots")
async def create_snapshot(payload: SnapshotIn, db: Database = Depends(get_db)):
    try:
        res = await fb.upsert_snapshot(db, payload.model_dump(), overwrite=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await fb.refresh_genre_weights(db)
    return ok(res, "真实数据已回填，题材权重已按真实表现更新")


@router.post("/import/preview")
async def import_preview(payload: ImportPreviewIn, db: Database = Depends(get_db)):
    rows, errors = fb.parse_import_text(payload.text)
    existing_keys = set()
    async for s in db.col("performance_snapshots").find(
            {}, {"work_type": 1, "work_id": 1, "title": 1, "date": 1}):
        existing_keys.add((s.get("work_type"), s.get("work_id") or s.get("title"),
                           s.get("date")))
    preview = []
    for r in rows[:fb.MAX_IMPORT_ROWS]:
        item = dict(r)
        item["will_update"] = fb.snapshot_key(r) in existing_keys
        preview.append(item)
    return ok({"rows": preview, "errors": errors[:100],
               "total": len(preview),
               "truncated": len(rows) > len(preview),
               "will_update_count": sum(1 for r in preview if r["will_update"])},
              "导入预览生成，未写入；确认后才落库")


@router.post("/import/confirm")
async def import_confirm(payload: ImportConfirmIn, db: Database = Depends(get_db)):
    inserted = updated = skipped = 0
    errors = []
    for i, row in enumerate(payload.rows, start=1):
        try:
            res = await fb.upsert_snapshot(
                db, row, overwrite=payload.confirm_overwrite)
        except ValueError as e:
            errors.append(f"第{i}行：{e}")
            continue
        if res["status"] == "inserted":
            inserted += 1
        elif res["status"] == "updated":
            updated += 1
        else:
            skipped += 1
    await fb.refresh_genre_weights(db)
    await db.log("feedback", f"真实数据导入：新增{inserted} 更新{updated} 跳过{skipped}")
    return ok({"inserted": inserted, "updated": updated, "skipped": skipped,
               "errors": errors[:30]}, "真实数据导入完成")


@router.post("/weights/refresh")
async def refresh_weights(db: Database = Depends(get_db)):
    try:
        res = await fb.refresh_genre_weights(db, actor="用户")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return ok(res, "题材权重已按真实数据重算（有界、小样本收缩）")


@router.post("/threshold/confirm")
async def confirm_threshold(payload: ThresholdConfirmIn,
                            db: Database = Depends(get_db)):
    try:
        res = await fb.confirm_threshold(db, payload.setting_key, payload.value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(res, "阈值已按你的确认生效，可在调整记录回滚")


@router.post("/adjustments/{adjustment_id}/rollback")
async def rollback(adjustment_id: str, db: Database = Depends(get_db)):
    try:
        res = await fb.rollback_adjustment(db, adjustment_id)
    except ValueError as e:
        code = 409 if "后续调整" in str(e) or "刚被" in str(e) else 400
        raise HTTPException(status_code=code, detail=str(e))
    return ok(res, "已回滚到调整前")
