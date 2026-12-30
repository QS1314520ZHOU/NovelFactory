"""模块A 市场研究：公开来源管理、手工 CSV 导入导出、合规公开页面采集、历史对比、趋势/竞争分析、市场报告。"""
from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..agents import market_report_agent
from ..db import Database
from ..deps import get_db, ok
from ..utils import (new_id, now, page_args, paged, parse_csv_text, parse_dt, serialize, to_csv_text)

router = APIRouter(prefix="/market", tags=["market"])

ENTRY_COLUMNS = ["title", "author", "genre", "category", "rank", "ranking_name", "word_count", "status",
                 "score", "public_evaluation", "reader_feedback", "credibility", "collected_at", "source_url", "tags"]
USER_AGENT = "NovelFactoryBot/1.0 (public market research; respects robots.txt)"


class SourceIn(BaseModel):
    name: str
    url: str = ""
    access_type: str = "manual_csv"     # manual_csv | public_web | public_api
    trust_level: str = "中"
    notes: str = ""
    enabled: bool = True


class ImportIn(BaseModel):
    csv_text: str
    source_name: str = "手工CSV导入"
    source_id: str | None = None
    category: str = "榜单"
    credibility: float = 0.7
    collected_at: str | None = None


class CollectIn(BaseModel):
    url: str
    source_name: str = "公开页面"
    genre: str = ""
    credibility: float = 0.5


class ReportIn(BaseModel):
    days: int = 90
    limit: int = 80
    title: str = ""


# ---------------- 来源 ----------------
@router.get("/sources")
async def list_sources(db: Database = Depends(get_db)):
    items = [serialize(s) async for s in db.col("market_sources").find({}).sort("created_at", -1)]
    return ok({"items": items, "total": len(items)})


@router.post("/sources")
async def create_source(payload: SourceIn, db: Database = Depends(get_db)):
    if await db.col("market_sources").find_one({"name": payload.name}):
        raise HTTPException(status_code=409, detail="来源名称已存在")
    doc = {"_id": new_id("msrc_"), **payload.model_dump(), "last_collected_at": None,
           "created_at": now(), "updated_at": now()}
    await db.col("market_sources").insert_one(doc)
    return ok(serialize(doc), "来源已创建")


@router.put("/sources/{source_id}")
async def update_source(source_id: str, payload: SourceIn, db: Database = Depends(get_db)):
    src = await db.col("market_sources").find_one({"_id": source_id})
    if not src:
        raise HTTPException(status_code=404, detail="来源不存在")
    await db.col("market_sources").update_one({"_id": source_id}, {"$set": {**payload.model_dump(), "updated_at": now()}})
    return ok(serialize(await db.col("market_sources").find_one({"_id": source_id})), "来源已更新")


@router.delete("/sources/{source_id}")
async def delete_source(source_id: str, db: Database = Depends(get_db)):
    res = await db.col("market_sources").delete_one({"_id": source_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="来源不存在")
    return ok(None, "来源已删除")


# ---------------- 数据条目 ----------------
@router.get("/entries")
async def list_entries(page: int = 1, page_size: int = 20, genre: str = "", source: str = "", search: str = "",
                       db: Database = Depends(get_db)):
    q: dict = {}
    if genre:
        q["genre"] = genre
    if source:
        q["source_name"] = source
    if search:
        q["$or"] = [{"title": {"$regex": search, "$options": "i"}}, {"author": {"$regex": search, "$options": "i"}}]
    total = await db.col("market_entries").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [serialize(d) async for d in db.col("market_entries").find(q).sort("collected_at", -1).skip(skip).limit(limit)]
    genres = sorted(await db.col("market_entries").distinct("genre"))
    sources = sorted(await db.col("market_entries").distinct("source_name"))
    data = paged(items, total, page, page_size)
    data["facets"] = {"genres": [g for g in genres if g], "sources": [s for s in sources if s]}
    return ok(data)


@router.post("/entries/import")
async def import_entries(payload: ImportIn, db: Database = Depends(get_db)):
    rows = parse_csv_text(payload.csv_text)
    if not rows:
        raise HTTPException(status_code=400, detail="CSV 为空或没有有效数据行")
    if len(rows) > 5000:
        raise HTTPException(status_code=400, detail="单次导入最多 5000 行")
    source_id = payload.source_id
    source_name = payload.source_name
    if source_id:
        src = await db.col("market_sources").find_one({"_id": source_id})
        if not src:
            raise HTTPException(status_code=404, detail="来源不存在")
        source_name = src["name"]
    elif not await db.col("market_sources").find_one({"name": source_name}):
        await db.col("market_sources").insert_one({
            "_id": new_id("msrc_"), "name": source_name, "url": "", "access_type": "manual_csv",
            "trust_level": "中", "notes": "由 CSV 导入自动创建", "enabled": True,
            "last_collected_at": now(), "created_at": now(), "updated_at": now()})
    collected_default = parse_dt(payload.collected_at) or now()
    inserted, skipped, errors = 0, 0, []
    batch_id = new_id("mkt_")
    for i, r in enumerate(rows, start=2):
        title = (r.get("title") or r.get("书名") or r.get("作品") or "").strip()
        if not title:
            errors.append(f"第{i}行缺少 title/书名")
            continue
        genre = (r.get("genre") or r.get("题材") or "").strip()
        rank_raw = (r.get("rank") or r.get("榜单位置") or "").strip()
        try:
            rank = int(float(rank_raw)) if rank_raw else None
        except ValueError:
            rank = None
        try:
            cred = float(r.get("credibility") or payload.credibility)
        except ValueError:
            cred = payload.credibility
        cred = max(0.0, min(1.0, cred))
        collected = parse_dt((r.get("collected_at") or "").strip()) or collected_default
        collected = collected.replace(microsecond=0)
        source_row = (r.get("source") or "").strip() or source_name
        dedupe = hashlib.sha1("|".join([source_row, title, genre, collected.strftime("%Y-%m-%d"), str(rank or "")]).encode()).hexdigest()
        doc = {
            "_id": new_id("mentry_"), "batch_id": batch_id, "source_id": source_id, "source_name": source_row,
            "collected_at": collected, "category": (r.get("category") or payload.category or "榜单").strip(),
            "genre": genre, "title": title[:80], "author": (r.get("author") or r.get("作者") or "")[:40],
            "public_info": {"word_count": r.get("word_count") or "", "status": r.get("status") or "",
                            "score": r.get("score") or ""},
            "rank": rank, "ranking_name": (r.get("ranking_name") or r.get("榜单") or "").strip(),
            "reader_feedback": (r.get("reader_feedback") or r.get("公开评价") or r.get("public_evaluation") or "")[:500],
            "credibility": cred, "source_url": (r.get("source_url") or "").strip(),
            "tags": [t.strip() for t in re.split(r"[,，;；|]", (r.get("tags") or r.get("标签") or "")) if t.strip()][:10],
            "dedupe_key": dedupe, "imported_at": now(), "created_at": now(),
        }
        try:
            await db.col("market_entries").insert_one(doc)
            inserted += 1
        except Exception:
            skipped += 1
    await db.col("market_sources").update_one({"name": source_name}, {"$set": {"last_collected_at": now(), "updated_at": now()}})
    await db.log("market", f"导入市场数据：新增 {inserted} 条，跳过重复 {skipped} 条，来源 {source_name}", batch_id=batch_id)
    return ok({"inserted": inserted, "skipped_duplicates": skipped, "errors": errors[:30], "batch_id": batch_id,
               "total_rows": len(rows)}, "导入完成")


@router.get("/entries/export")
async def export_entries(genre: str = "", source: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if genre:
        q["genre"] = genre
    if source:
        q["source_name"] = source
    rows = []
    async for d in db.col("market_entries").find(q).sort("collected_at", -1).limit(5000):
        d = serialize(d)
        d["collected_at"] = d.get("collected_at", "")
        d["source"] = d.get("source_name", "")
        d["tags"] = ",".join(d.get("tags") or [])
        rows.append(d)
    csv_text = to_csv_text(rows, ENTRY_COLUMNS + ["source"])
    return ok({"csv_text": csv_text, "rows": len(rows), "filename": "market_entries.csv"})


@router.post("/collect")
async def collect_public_page(payload: CollectIn, db: Database = Depends(get_db)):
    """只采集 robots.txt 允许的公开页面；不登录、不绕过验证码、不采集个人信息。"""
    parsed = urlparse(payload.url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="仅支持 http/https 公开页面")
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    allowed = True
    robots_note = ""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            rb = await client.get(robots_url, headers={"User-Agent": USER_AGENT})
            if rb.status_code == 200:
                rp = RobotFileParser()
                rp.parse(rb.text.splitlines())
                allowed = rp.can_fetch(USER_AGENT, payload.url)
                robots_note = "robots.txt 允许" if allowed else "robots.txt 禁止采集该路径"
            else:
                robots_note = f"robots.txt 不可用（HTTP {rb.status_code}），保守起见不采集"
                allowed = False
    except Exception as e:  # noqa: BLE001
        robots_note = f"robots.txt 检查失败：{str(e)[:80]}"
        allowed = False
    if not allowed:
        await db.log("market_collect", f"拒绝采集 {payload.url}：{robots_note}", level="WARNING")
        raise HTTPException(status_code=403, detail=f"无法合规采集：{robots_note}。请使用手工 CSV 导入。")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            r = await client.get(payload.url, headers={"User-Agent": USER_AGENT})
            r.raise_for_status()
            html = r.text
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"公开页面获取失败：{str(e)[:120]}")
    m = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.S | re.I)
    title = re.sub(r"\s+", " ", m.group(1)).strip()[:80] if m else parsed.netloc
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()[:3000]
    source_id = None
    src = await db.col("market_sources").find_one({"name": payload.source_name})
    if not src:
        src_doc = {"_id": new_id("msrc_"), "name": payload.source_name, "url": f"{parsed.scheme}://{parsed.netloc}",
                   "access_type": "public_web", "trust_level": "中", "notes": "公开页面采集自动创建", "enabled": True,
                   "last_collected_at": now(), "created_at": now(), "updated_at": now()}
        await db.col("market_sources").insert_one(src_doc)
        src = src_doc
    source_id = src["_id"]
    collected = now().replace(microsecond=0)
    dedupe = hashlib.sha1(f"{source_id}|{payload.url}|{collected.strftime('%Y-%m-%d %H:%M')}".encode()).hexdigest()
    doc = {
        "_id": new_id("mentry_"), "batch_id": new_id("mkt_"), "source_id": source_id, "source_name": src["name"],
        "collected_at": collected, "category": "公开页面", "genre": payload.genre, "title": title, "author": "",
        "public_info": {"url": payload.url, "robots": robots_note, "excerpt": text[:1500]},
        "rank": None, "ranking_name": "", "reader_feedback": "", "credibility": payload.credibility,
        "source_url": payload.url, "tags": ["公开页面"], "dedupe_key": dedupe, "imported_at": now(), "created_at": now(),
    }
    try:
        await db.col("market_entries").insert_one(doc)
    except Exception:
        raise HTTPException(status_code=409, detail="该公开页面在短时间内已采集过")
    await db.col("market_sources").update_one({"_id": source_id}, {"$set": {"last_collected_at": now(), "updated_at": now()}})
    await db.log("market_collect", f"合规采集公开页面成功：{payload.url}", robots=robots_note)
    return ok({"entry": serialize(doc), "robots": robots_note}, "公开页面采集成功（已遵守 robots.txt，无登录/无个人信息）")


# ---------------- 分析 ----------------
@router.get("/analysis")
async def market_analysis(db: Database = Depends(get_db)):
    entries = [serialize(e) async for e in db.col("market_entries").find({})]
    if not entries:
        return ok({"has_data": False, "total_entries": 0, "genres": [], "batches": [], "competition": [],
                   "message": "暂无市场数据，请先导入 CSV 或合规采集公开页面"})
    batches: dict[str, dict] = {}
    for e in entries:
        b = e.get("batch_id") or "unknown"
        d = batches.setdefault(b, {"batch_id": b, "count": 0, "collected_at": e.get("collected_at"), "genres": {}})
        d["count"] += 1
        g = e.get("genre") or "未分类"
        d["genres"][g] = d["genres"].get(g, 0) + 1
        if not d["collected_at"] or (e.get("collected_at") and e["collected_at"] < d["collected_at"]):
            d["collected_at"] = e.get("collected_at")
    batch_list = sorted(batches.values(), key=lambda x: x.get("collected_at") or "")
    latest, previous = (batch_list[-1], batch_list[-2]) if len(batch_list) >= 2 else (batch_list[-1], None)
    genres: dict[str, dict] = {}
    for e in entries:
        g = e.get("genre") or "未分类"
        d = genres.setdefault(g, {"genre": g, "entries": 0, "ranks": [], "scores": [], "credibilities": [], "titles": set()})
        d["entries"] += 1
        d["titles"].add(e.get("title"))
        if e.get("rank") is not None:
            d["ranks"].append(e["rank"])
        try:
            if (e.get("public_info") or {}).get("score") not in (None, ""):
                d["scores"].append(float(e["public_info"]["score"]))
        except Exception:
            pass
        d["credibilities"].append(float(e.get("credibility") or 0))
    total = len(entries)
    genre_rows = []
    for g, d in genres.items():
        latest_n = (latest["genres"].get(g, 0) if latest else 0)
        prev_n = (previous["genres"].get(g, 0) if previous else 0)
        trend = "持平"
        if previous is not None:
            trend = "上升" if latest_n > prev_n else ("下降" if latest_n < prev_n else "持平")
        elif len(batch_list) == 1:
            trend = "样本不足"
        avg_rank = round(sum(d["ranks"]) / len(d["ranks"]), 1) if d["ranks"] else None
        best_rank = min(d["ranks"]) if d["ranks"] else None
        genre_rows.append({
            "genre": g, "entries": d["entries"], "share": round(d["entries"] / total, 3),
            "avg_rank": avg_rank, "best_rank": best_rank,
            "avg_score": round(sum(d["scores"]) / len(d["scores"]), 2) if d["scores"] else None,
            "avg_credibility": round(sum(d["credibilities"]) / len(d["credibilities"]), 2),
            "latest_batch_entries": latest_n, "previous_batch_entries": prev_n, "trend": trend,
            "heat": round(d["entries"] / total * 100 + (10 if trend == "上升" else 0), 1),
        })
    genre_rows.sort(key=lambda x: x["entries"], reverse=True)
    top_share = genre_rows[0]["share"] if genre_rows else 0
    competition = [{"genre": g["genre"], "entries": g["entries"], "share": g["share"],
                    "avg_rank": g["avg_rank"],
                    "competition_level": "高" if g["share"] >= 0.3 else ("中" if g["share"] >= 0.12 else "低")}
                   for g in genre_rows]
    return ok({
        "has_data": True, "total_entries": total, "distinct_titles": len({e.get("title") for e in entries}),
        "genre_count": len(genre_rows), "genres": genre_rows, "competition": competition,
        "batches": [{"batch_id": b["batch_id"], "count": b["count"], "collected_at": b["collected_at"]} for b in batch_list],
        "homogenization": {"top_genre_share": top_share,
                           "warning": ("头部题材占比过高（%.0f%%），存在同质化与竞争拥挤风险" % (top_share * 100)) if top_share >= 0.4 else "题材分布相对分散"},
        "latest_batch_id": latest.get("batch_id") if latest else None,
    })


# ---------------- 报告 ----------------
@router.get("/reports")
async def list_reports(page: int = 1, page_size: int = 10, db: Database = Depends(get_db)):
    total = await db.col("market_reports").count_documents({})
    skip, limit = page_args(page, page_size)
    items = [serialize(r) async for r in db.col("market_reports").find({}).sort("created_at", -1).skip(skip).limit(limit)]
    return ok(paged(items, total, page, page_size))


@router.post("/reports/generate")
async def generate_report(payload: ReportIn, db: Database = Depends(get_db)):
    since = now() - timedelta(days=max(1, payload.days))
    entries = [serialize(e) async for e in db.col("market_entries").find({"collected_at": {"$gte": since}}).sort("collected_at", -1).limit(max(1, min(payload.limit, 200)))]
    if not entries:
        entries = [serialize(e) async for e in db.col("market_entries").find({}).sort("collected_at", -1).limit(max(1, min(payload.limit, 200)))]
    try:
        report = await market_report_agent(db, entries=entries)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"市场报告生成失败：{str(e)[:200]}")
    doc = {
        "_id": new_id("mrep_"), "title": payload.title or report.get("title") or "市场研究报告",
        "period": report.get("period", ""), "summary": report.get("summary", ""),
        "hot_genres": report.get("hot_genres", []), "reader_preferences": report.get("reader_preferences", []),
        "competition_analysis": report.get("competition_analysis", {}),
        "homogenization_risks": report.get("homogenization_risks", []),
        "topic_suggestions": report.get("topic_suggestions", []),
        "confidence": report.get("confidence", 0), "sources": sorted({e.get("source_name") for e in entries if e.get("source_name")}),
        "data_snapshot": {"entry_count": len(entries), "batch_ids": sorted({e.get("batch_id") for e in entries if e.get("batch_id")}),
                          "collected_from": min((e.get("collected_at") for e in entries if e.get("collected_at")), default=None),
                          "collected_to": max((e.get("collected_at") for e in entries if e.get("collected_at")), default=None)},
        "report": report, "created_at": now(),
    }
    await db.col("market_reports").insert_one(doc)
    await db.log("market", f"生成市场研究报告《{doc['title']}》（基于 {len(entries)} 条数据）")
    return ok(serialize(doc), "市场研究报告已生成")


@router.get("/reports/{report_id}")
async def get_report(report_id: str, db: Database = Depends(get_db)):
    r = await db.col("market_reports").find_one({"_id": report_id})
    if not r:
        raise HTTPException(status_code=404, detail="报告不存在")
    return ok(serialize(r))


@router.delete("/reports/{report_id}")
async def delete_report(report_id: str, db: Database = Depends(get_db)):
    res = await db.col("market_reports").delete_one({"_id": report_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="报告不存在")
    return ok(None, "报告已删除")
