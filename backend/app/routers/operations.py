"""模块H 运营管理：仅使用合法导入的真实数据；没有数据显示“未知”，绝不编造。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..agents import ops_analyst_agent
from ..db import Database, DuplicateKeyError
from ..deps import get_db, ok
from ..utils import cost_match, new_id, now, page_args, paged, parse_csv_text, parse_dt, serialize

router = APIRouter(prefix="/operations", tags=["operations"])

METRIC_TYPES = ["reads", "retention", "revenue", "reader_feedback", "favorites", "chapter_reads", "other"]
# 兼容中文指标名（导入 CSV 的“指标”列可直接写中文）
METRIC_ALIASES = {"阅读量": "reads", "阅读": "reads", "留存": "retention", "留存率": "retention",
                  "收益": "revenue", "收入": "revenue", "读者反馈": "reader_feedback", "反馈": "reader_feedback",
                  "收藏": "favorites", "章节阅读": "chapter_reads", "章节阅读量": "chapter_reads", "其他": "other"}


class MetricImportIn(BaseModel):
    project_id: str
    csv_text: str
    source: str = "手工CSV导入"


class AdviceIn(BaseModel):
    project_id: str


@router.post("/metrics/import")
async def import_metrics(payload: MetricImportIn, db: Database = Depends(get_db)):
    if not await db.col("projects").find_one({"_id": payload.project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    try:
        rows = parse_csv_text(payload.csv_text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not rows:
        raise HTTPException(status_code=400, detail="CSV 为空或没有有效数据行")
    if len(rows) > 5000:
        raise HTTPException(status_code=400, detail="单次导入最多 5000 行")
    inserted, updated, errors = 0, 0, []
    for i, r in enumerate(rows, start=2):
        date = (r.get("date") or r.get("日期") or "").strip()
        metric_type = (r.get("metric_type") or r.get("指标") or "").strip()
        metric_type = METRIC_ALIASES.get(metric_type, metric_type)
        value_raw = (r.get("value") or r.get("数值") or "").strip()
        if not date or not metric_type or value_raw == "":
            errors.append(f"第{i}行缺少 date / metric_type / value")
            continue
        if metric_type not in METRIC_TYPES:
            errors.append(f"第{i}行指标类型无效：{metric_type}（可选：阅读量/留存率/收益/读者反馈/收藏/章节阅读/其他）")
            continue
        d = parse_dt(date)
        if not d:
            errors.append(f"第{i}行日期格式无效（需 YYYY-MM-DD）")
            continue
        try:
            value = float(value_raw)
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError("non-finite")
        except ValueError:
            errors.append(f"第{i}行 value 不是有限数字")
            continue
        extra = {}
        cn_raw = r.get("chapter_number") or r.get("章节号") or r.get("章节")
        if cn_raw:
            try:
                extra["chapter_number"] = int(float(cn_raw))
            except ValueError:
                pass
        note = r.get("note") or r.get("备注")
        if note:
            extra["note"] = note
        source = (r.get("source") or payload.source or "手工CSV导入").strip()
        doc_filter = {"project_id": payload.project_id, "date": d.strftime("%Y-%m-%d"),
                      "metric_type": metric_type, "source": source,
                      "extra.chapter_number": extra.get("chapter_number")}
        set_doc = {"value": value, "extra": extra, "updated_at": now()}
        # 自然键唯一索引兜底：upsert 同一自然键只保留一条（导入内重复行后行覆盖）
        res = await db.col("performance_metrics").update_one(
            doc_filter, {"$set": set_doc}, upsert=False)
        if res.matched_count:
            updated += 1
        else:
            try:
                await db.col("performance_metrics").insert_one({
                    "_id": new_id("metric_"),
                    **{k: v for k, v in doc_filter.items() if k != "extra.chapter_number"},
                    **set_doc, "imported_at": now()})
                inserted += 1
            except DuplicateKeyError:
                await db.col("performance_metrics").update_one(
                    doc_filter, {"$set": set_doc})
                updated += 1
    await db.log("operations", f"导入运营数据：新增 {inserted}，更新 {updated}，来源 {payload.source}",
                 project_id=payload.project_id)
    return ok({"inserted": inserted, "updated": updated, "errors": errors[:30], "total_rows": len(rows)}, "运营数据导入完成")


@router.get("/metrics")
async def list_metrics(page: int = 1, page_size: int = 20, project_id: str = "", metric_type: str = "",
                       db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if metric_type:
        q["metric_type"] = metric_type
    total = await db.col("performance_metrics").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [serialize(m) async for m in db.col("performance_metrics").find(q).sort([("date", -1), ("metric_type", 1)]).skip(skip).limit(limit)]
    return ok(paged(items, total, page, page_size))


@router.get("/overview")
async def ops_overview(project_id: str = "", db: Database = Depends(get_db)):
    q = {"project_id": project_id} if project_id else {}
    metrics = [serialize(m) async for m in db.col("performance_metrics").find(q).sort("date", 1)]
    projects = [p async for p in db.col("projects").find({"_id": project_id} if project_id else {})]
    # 成本（来自真实模型调用日志）
    cost_q = {"project_id": project_id} if project_id else {}
    cost_agg = await db.col("model_usage").aggregate([
        {"$match": cost_match(cost_q)}, {"$group": {"_id": "$project_id", "cost": {"$sum": "$cost"}, "tokens": {"$sum": "$total_tokens"},
                                        "calls": {"$sum": 1}}}]).to_list(100)
    cost_by_project = {c["_id"]: {"cost": round(c["cost"], 6), "tokens": c["tokens"], "calls": c["calls"]} for c in cost_agg}

    def series(mtype: str) -> list[dict]:
        return [{"date": m["date"], "value": m["value"], "source": m.get("source"), "extra": m.get("extra", {})}
                for m in metrics if m["metric_type"] == mtype]

    def latest(mtype: str):
        s = series(mtype)
        return s[-1]["value"] if s else None

    has_reads = any(m["metric_type"] in ("reads", "chapter_reads") for m in metrics)
    has_retention = any(m["metric_type"] == "retention" for m in metrics)
    has_revenue = any(m["metric_type"] == "revenue" for m in metrics)
    feedback = [m for m in metrics if m["metric_type"] == "reader_feedback"]

    # 章节表现：只有存在 chapter_reads 数据时才展示
    chapter_perf = []
    chapter_reads = series("chapter_reads")
    for s in chapter_reads:
        cn = (s.get("extra") or {}).get("chapter_number")
        title = ""
        if cn is not None:
            ch = await db.col("chapters").find_one({"chapter_number": cn, **({"project_id": project_id} if project_id else {})}, {"title": 1}) if project_id else None
            title = (ch or {}).get("title", "")
        chapter_perf.append({"chapter_number": cn, "title": title, "date": s["date"], "reads": s["value"]})

    # 投入产出：只有存在真实收益数据时才计算，否则为未知
    cost_total = round(sum(c["cost"] for c in cost_by_project.values()), 6)
    revenue_total = sum(s["value"] for s in series("revenue")) if has_revenue else None
    roi_by_project = []
    for p in projects:
        pid = p["_id"]
        cost = cost_by_project.get(pid, {}).get("cost", 0.0)
        rev_vals = [m["value"] for m in metrics if m["project_id"] == pid and m["metric_type"] == "revenue"]
        rev = sum(rev_vals) if rev_vals else None
        roi_by_project.append({"project_id": pid, "project_name": p.get("name"), "status": p.get("status"),
                               "cost": cost, "revenue": rev, "roi": (round((rev - cost) / cost, 3) if (rev is not None and cost > 0) else None),
                               "profit": (round(rev - cost, 4) if rev is not None else None)})
    return ok({
        "has_data": bool(metrics),
        "project_id": project_id or None,
        "data_note": "以下数值全部来自用户合法导入的真实数据与系统实际模型调用日志；未导入的指标显示为未知(null)。",
        "kpis": {
            "reads_trend": series("reads"), "reads_latest": latest("reads"),
            "retention_series": series("retention"), "retention_latest": latest("retention"),
            "revenue_series": series("revenue"), "revenue_total": revenue_total,
            "feedback": [{"date": m["date"], "content": m.get("extra", {}).get("note") or str(m["value"]), "source": m.get("source")} for m in feedback][-50:],
            "favorites_latest": latest("favorites"),
            "cost_total": cost_total,
            "cost_by_project": [{"project_id": k, **v} for k, v in cost_by_project.items()],
            "roi_by_project": roi_by_project,
            "chapter_performance": chapter_perf[:200],
            "unknown": [name for name, ok_ in (("阅读量", has_reads), ("读者留存", has_retention), ("实际收益", has_revenue)) if not ok_],
        },
        "projects": [{"id": p["_id"], "name": p.get("name"), "status": p.get("status"), "genre": p.get("genre")} for p in projects],
        "metric_count": len(metrics),
    })


@router.post("/advice")
async def ops_advice(payload: AdviceIn, db: Database = Depends(get_db)):
    project = await db.col("projects").find_one({"_id": payload.project_id})
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    metrics = [serialize(m) async for m in db.col("performance_metrics").find({"project_id": payload.project_id}).sort("date", 1).limit(200)]
    cost_agg = await db.col("model_usage").aggregate([
        {"$match": cost_match({"project_id": payload.project_id})},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}, "tokens": {"$sum": "$total_tokens"}, "calls": {"$sum": 1}}}]).to_list(1)
    cost_summary = {"cost": round(cost_agg[0]["cost"], 6) if cost_agg else 0.0,
                    "tokens": cost_agg[0]["tokens"] if cost_agg else 0, "calls": cost_agg[0]["calls"] if cost_agg else 0}
    try:
        advice = await ops_analyst_agent(db, project, metrics, cost_summary)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"运营分析失败：{str(e)[:200]}")
    doc = {"_id": new_id("ops_"), "project_id": payload.project_id, "advice": advice,
           "model_attribution": advice.pop("_model_attribution", None)
           if isinstance(advice, dict) else None,
           "based_on_metrics": len(metrics), "cost_summary": cost_summary, "created_at": now()}
    await db.col("ops_reports").insert_one(doc)
    return ok(serialize(doc), "运营分析建议已生成")


@router.get("/advice")
async def get_ops_advice(project_id: str, db: Database = Depends(get_db)):
    doc = await db.col("ops_reports").find_one({"project_id": project_id}, sort=[("created_at", -1)])
    return ok(serialize(doc) if doc else None)
