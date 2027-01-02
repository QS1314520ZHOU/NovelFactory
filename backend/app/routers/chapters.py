"""章节管理、版本对比、审稿记录、原创性检查、合规审查。"""
from __future__ import annotations

import re

import difflib

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import checks
from ..attribution import ensure_attribution, model_summary
from ..db import Database
from ..deps import get_db, ok
from ..utils import format_publish_text, now, page_args, paged, serialize, split_paragraphs
from ..volumes import chapter_volume_fields, project_volumes

router = APIRouter(tags=["chapters"])


async def _version_item(db, v: dict) -> dict:
    item = serialize(v)
    src = v.get("source")
    tt = {"draft": "chapter_draft", "revision": "chapter_revise",
          "final": None}.get(src)
    agent = "quality_reviewer" if src == "typo_correction" else "writer"
    item["model_attribution"] = serialize(await ensure_attribution(
        db, v, agent=agent, task_type=tt or ("quality_review" if agent != "writer" else None),
        task_types=None if tt else ["chapter_draft", "chapter_revise"],
        stage=src))
    return item


async def _review_item(db, r: dict, agent: str, task_type: str) -> dict:
    item = serialize(r)
    item["model_attribution"] = serialize(await ensure_attribution(
        db, r, agent=agent, task_type=task_type))
    return item


# ---------------- 章节 ----------------
async def _volumes_map(db: Database, project_ids) -> dict:
    out = {}
    for pid in {p for p in project_ids if p}:
        proj = await db.col("projects").find_one({"_id": pid}, {"volumes": 1, "name": 1})
        out[pid] = (project_volumes(proj), (proj or {}).get("name", ""))
    return out


@router.get("/chapters")
async def list_chapters(page: int = 1, page_size: int = 12, project_id: str = "", status: str = "",
                        search: str = "", volume: int = 0, db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if status:
        q["status"] = status
    if search:
        q["$or"] = [{"title": {"$regex": re.escape(search), "$options": "i"}}, {"summary": {"$regex": re.escape(search), "$options": "i"}}]
    skip, limit = page_args(page, page_size)
    if volume:
        # 按卷筛选：归属按章号计算，取候选后过滤再分页
        candidates = [c async for c in db.col("chapters").find(
            q, {"content": 0, "shingle_hashes": 0}).sort([("project_id", 1), ("chapter_number", 1)])]
        vmap = await _volumes_map(db, [c.get("project_id") for c in candidates])
        matched = []
        for c in candidates:
            volumes, pname = vmap.get(c.get("project_id"), ([], ""))
            fields = chapter_volume_fields(volumes, c.get("chapter_number"))
            if fields["volume_number"] == volume:
                item = serialize(c)
                item.update(fields)
                item["project_name"] = pname
                item["has_content"] = True
                matched.append(item)
        total = len(matched)
        items = matched[skip:skip + limit]
    else:
        total = await db.col("chapters").count_documents(q)
        raw = [c async for c in db.col("chapters").find(
            q, {"content": 0, "shingle_hashes": 0}).sort(
            [("project_id", 1), ("chapter_number", 1)]).skip(skip).limit(limit)]
        vmap = await _volumes_map(db, [c.get("project_id") for c in raw])
        items = []
        for c in raw:
            volumes, pname = vmap.get(c.get("project_id"), ([], ""))
            item = serialize(c)
            item.update(chapter_volume_fields(volumes, c.get("chapter_number")))
            item["project_name"] = pname
            item["has_content"] = True
            items.append(item)
    data = paged(items, total, page, page_size)
    data["facets"] = {"statuses": ["RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED", "PUBLISH_PENDING", "PUBLISHED", "FAILED", "QUARANTINED"]}
    return ok(data)


@router.get("/chapters/{chapter_id}")
async def get_chapter(chapter_id: str, db: Database = Depends(get_db)):
    c = await db.col("chapters").find_one({"_id": chapter_id}, {"shingle_hashes": 0})
    if not c:
        raise HTTPException(status_code=404, detail="章节不存在")
    data = serialize(c)
    proj = await db.col("projects").find_one({"_id": c.get("project_id")}, {"volumes": 1, "name": 1})
    data.update(chapter_volume_fields(project_volumes(proj), c.get("chapter_number")))
    data["project_name"] = (proj or {}).get("name", "")
    # 段间空行的可粘贴文本（前端「复制正文」用，粘贴到番茄后台保留段落）
    gate_hard = [i for i in checks.chapter_gate_issues(
        c.get("content") or "", c.get("title") or "")
        if i.get("severity") in ("major", "critical")]
    data["publish_blocked_reasons"] = [
        f"{i['type']}：{i['evidence']}" for i in gate_hard]
    data["publish_text"] = "" if gate_hard else format_publish_text(
        c.get("title", ""), c.get("content", ""), c.get("chapter_number"))
    data["reviews"] = [await _review_item(db, r, "quality_reviewer", "quality_review")
                       async for r in db.col("reviews").find({"chapter_id": chapter_id}).sort("created_at", 1)]
    data["originality_checks"] = [await _review_item(db, r, "originality_reviewer", "originality_review")
                                  async for r in db.col("originality_checks").find({"chapter_id": chapter_id}).sort("created_at", 1)]
    data["compliance_checks"] = [await _review_item(db, r, "compliance_reviewer", "compliance_review")
                                 async for r in db.col("compliance_checks").find({"chapter_id": chapter_id}).sort("created_at", 1)]
    _vers = [v async for v in db.col("chapter_versions").find(
        {"chapter_id": chapter_id}, {"content": 0}).sort("version_number", 1)]
    data["versions"] = [await _version_item(db, v) for v in _vers]
    _cur = next((v for v in data["versions"]
                 if v.get("id") == data.get("current_version_id")
                 or v.get("_id") == data.get("current_version_id")), None)
    data["model_attribution"] = (_cur or {}).get("model_attribution")
    data["model_composition"] = serialize(await model_summary(
        db, project_id=c.get("project_id")))
    return ok(data)


@router.get("/chapters/{chapter_id}/versions")
async def list_versions(chapter_id: str, db: Database = Depends(get_db)):
    if not await db.col("chapters").find_one({"_id": chapter_id}):
        raise HTTPException(status_code=404, detail="章节不存在")
    items = [await _version_item(db, v) async for v in db.col("chapter_versions").find({"chapter_id": chapter_id}, {"content": 0}).sort("version_number", 1)]
    return ok({"items": items, "total": len(items)})


@router.get("/chapter-versions/{version_id}")
async def get_version(version_id: str, db: Database = Depends(get_db)):
    v = await db.col("chapter_versions").find_one({"_id": version_id})
    if not v:
        raise HTTPException(status_code=404, detail="版本不存在")
    return ok(await _version_item(db, v))


@router.get("/chapters/{chapter_id}/versions/compare")
async def compare_versions(chapter_id: str, from_version: int, to_version: int, db: Database = Depends(get_db)):
    a = await db.col("chapter_versions").find_one({"chapter_id": chapter_id, "version_number": from_version})
    b = await db.col("chapter_versions").find_one({"chapter_id": chapter_id, "version_number": to_version})
    if not a or not b:
        raise HTTPException(status_code=404, detail="指定的版本不存在")
    pa, pb = split_paragraphs(a.get("content", "")), split_paragraphs(b.get("content", ""))
    sm = difflib.SequenceMatcher(None, pa, pb)
    diff = []
    stats = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            stats["unchanged"] += i2 - i1
            diff.append({"type": "equal", "old": pa[i1:i2], "new": pb[j1:j2]})
        elif tag == "delete":
            stats["removed"] += i2 - i1
            diff.append({"type": "removed", "old": pa[i1:i2], "new": []})
        elif tag == "insert":
            stats["added"] += j2 - j1
            diff.append({"type": "added", "old": [], "new": pb[j1:j2]})
        else:
            stats["changed"] += max(i2 - i1, j2 - j1)
            diff.append({"type": "changed", "old": pa[i1:i2], "new": pb[j1:j2]})
    return ok({
        "from": {"version_number": a["version_number"], "title": a.get("title"), "source": a.get("source"),
                 "word_count": a.get("word_count"), "created_at": a.get("created_at"), "content": a.get("content", ""),
                 "model_attribution": (await _version_item(db, a))["model_attribution"]},
        "to": {"version_number": b["version_number"], "title": b.get("title"), "source": b.get("source"),
               "word_count": b.get("word_count"), "created_at": b.get("created_at"), "content": b.get("content", ""),
               "model_attribution": (await _version_item(db, b))["model_attribution"]},
        "stats": stats, "diff": diff,
    })


@router.get("/chapters/{chapter_id}/reviews")
async def chapter_reviews(chapter_id: str, db: Database = Depends(get_db)):
    items = [await _review_item(db, r, "quality_reviewer", "quality_review")
             async for r in db.col("reviews").find({"chapter_id": chapter_id}).sort("created_at", 1)]
    return ok({"items": items, "total": len(items)})


# ---------------- 质量审查 ----------------
@router.get("/reviews")
async def list_reviews(page: int = 1, page_size: int = 12, project_id: str = "", chapter_id: str = "",
                       passed: str = "", severity: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if chapter_id:
        q["chapter_id"] = chapter_id
    if passed in ("true", "false"):
        q["passed"] = passed == "true"
    if severity:
        q["issues.severity"] = severity
    total = await db.col("reviews").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for r in db.col("reviews").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = await _review_item(db, r, "quality_reviewer", "quality_review")
        item["issue_counts"] = {"critical": sum(1 for i in r.get("issues", []) if i.get("severity") == "critical"),
                                "major": sum(1 for i in r.get("issues", []) if i.get("severity") == "major"),
                                "minor": sum(1 for i in r.get("issues", []) if i.get("severity") == "minor")}
        ch = await db.col("chapters").find_one({"_id": r.get("chapter_id")}, {"title": 1, "chapter_number": 1})
        item["chapter_title"] = (ch or {}).get("title", "")
        items.append(item)
    return ok(paged(items, total, page, page_size))


@router.get("/reviews/{review_id}")
async def get_review(review_id: str, db: Database = Depends(get_db)):
    r = await db.col("reviews").find_one({"_id": review_id})
    if not r:
        raise HTTPException(status_code=404, detail="审稿记录不存在")
    return ok(await _review_item(db, r, "quality_reviewer", "quality_review"))


# ---------------- 原创性检查 ----------------
@router.get("/originality-checks")
async def list_originality(page: int = 1, page_size: int = 12, project_id: str = "", chapter_id: str = "",
                           passed: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if chapter_id:
        q["chapter_id"] = chapter_id
    if passed in ("true", "false"):
        q["passed"] = passed == "true"
    total = await db.col("originality_checks").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for r in db.col("originality_checks").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = await _review_item(db, r, "originality_reviewer", "originality_review")
        ch = await db.col("chapters").find_one({"_id": r.get("chapter_id")}, {"title": 1, "chapter_number": 1})
        item["chapter_title"] = (ch or {}).get("title", "")
        items.append(item)
    return ok(paged(items, total, page, page_size))


@router.get("/originality-checks/{check_id}")
async def get_originality(check_id: str, db: Database = Depends(get_db)):
    r = await db.col("originality_checks").find_one({"_id": check_id})
    if not r:
        raise HTTPException(status_code=404, detail="原创性检查记录不存在")
    return ok(await _review_item(db, r, "originality_reviewer", "originality_review"))


# ---------------- 合规审查 ----------------
class ResolveIn(BaseModel):
    resolution: str
    action: str = "confirm_quarantine"     # confirm_quarantine | release_requires_rewrite | note


@router.get("/compliance-checks")
async def list_compliance(page: int = 1, page_size: int = 12, project_id: str = "", chapter_id: str = "",
                          passed: str = "", db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if chapter_id:
        q["chapter_id"] = chapter_id
    if passed in ("true", "false"):
        q["passed"] = passed == "true"
    total = await db.col("compliance_checks").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for r in db.col("compliance_checks").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = await _review_item(db, r, "compliance_reviewer", "compliance_review")
        ch = await db.col("chapters").find_one({"_id": r.get("chapter_id")}, {"title": 1, "chapter_number": 1, "status": 1})
        item["chapter_title"] = (ch or {}).get("title", "")
        item["chapter_status"] = (ch or {}).get("status", "")
        items.append(item)
    return ok(paged(items, total, page, page_size))


@router.get("/compliance-checks/{check_id}")
async def get_compliance(check_id: str, db: Database = Depends(get_db)):
    r = await db.col("compliance_checks").find_one({"_id": check_id})
    if not r:
        raise HTTPException(status_code=404, detail="合规检查记录不存在")
    return ok(await _review_item(db, r, "compliance_reviewer", "compliance_review"))


@router.post("/compliance-checks/{check_id}/resolve")
async def resolve_compliance(check_id: str, payload: ResolveIn, db: Database = Depends(get_db)):
    r = await db.col("compliance_checks").find_one({"_id": check_id})
    if not r:
        raise HTTPException(status_code=404, detail="合规检查记录不存在")
    if payload.action not in ("confirm_quarantine", "release_requires_rewrite",
                              "release", "note"):
        raise HTTPException(status_code=400, detail="未知处理动作")
    res = await db.col("compliance_checks").update_one({"_id": check_id}, {"$set": {
        "resolution": {"note": payload.resolution, "action": payload.action, "resolved_at": now()},
        "updated_at": now()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="合规检查记录不存在")
    if payload.action in ("release_requires_rewrite", "release"):
        # 释放隔离路径：章节/任务由 QUARANTINED 转 FAILED 待改写重产，
        # 不直接放行发布（改写后须重新走三路审查）
        await db.col("chapters").update_one(
            {"_id": r.get("chapter_id"), "status": "QUARANTINED"},
            {"$set": {"status": "FAILED", "publish_status": "blocked",
                      "updated_at": now()}})
        task = await db.col("agent_tasks").find_one(
            {"project_id": r.get("project_id"), "task_type": "write_chapter",
             "payload.chapter_number": r.get("chapter_number"),
             "status": "QUARANTINED"})
        if task:
            await db.transition_task(
                task, "FAILED", "合规隔离已人工释放，待改写后重新生产",
                extra_set={"error": "合规隔离已释放，待改写", "finished_at": now()},
                expect={"status": "QUARANTINED"})
    await db.log("compliance", f"记录合规问题处理结果：{payload.action} - {payload.resolution[:80]}",
                 project_id=r.get("project_id"), check_id=check_id)
    return ok(serialize(await db.col("compliance_checks").find_one({"_id": check_id})), "处理结果已记录")
