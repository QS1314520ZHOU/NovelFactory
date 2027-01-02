"""模块G 发布管理：发布包生成、发布前检查、待发布队列、人工发布结果回填。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from .. import config
from ..db import Database
from ..deps import get_db, ok
from ..publishing import (NO_AUTO_PUBLISH_NOTE, auto_fix_duplicate_titles,
                          deny_auto_publish, generate_meta_candidates,
                          mark_publish_failed, mark_published,
                          prepare_publish_job, publish_precheck,
                          precheck_report_markdown, rename_chapter_title,
                          signing_checklist, package_download_gate_errors, zip_package)
from ..detemplate import (changed_chapters, chapter_polish_publish_text,
                          estimate_detemplate, export_changed_package,
                          latest_detemplate, mark_chapter_replaced,
                          resume_detemplate, rollback_chapter_version,
                          rollback_to_original, start_detemplate)
from ..netguard import validate_http_url
from ..utils import page_args, paged, serialize
from ..volumes import chapter_volume_fields, project_volumes

router = APIRouter(prefix="/publishing", tags=["publishing"])


class PrepareIn(BaseModel):
    project_id: str
    chapter_ids: list[str] | None = None


class MarkPublishedIn(BaseModel):
    published_at: str | None = None
    result: str | None = None
    # 发布 URL 三名兼容：前端 url / 落库 external_url / published_url
    url: str | None = None
    external_url: str | None = None
    published_url: str | None = None


class MarkFailedIn(BaseModel):
    failure_reason: str


class RenameTitleIn(BaseModel):
    title: str


class DetemplateIn(BaseModel):
    scope: str = "all"          # all=全书全改（含已发布）/first3/opening3/first10/unpublished
    max_rounds: int = 2
    cost_cap: float = 0         # 0=本次不另设上限（仍受全局上限，默认100元）
    model_id: str | None = None  # 空=自动优先快模型（Flash类）
    chapter_ids: list[str] | None = None  # 指定章名单，只改名单内不合格章
    signing_mode: str = "semi_serial"  # 润色内部预检与界面签约模式一致


class RollbackVersionIn(BaseModel):
    version_number: int


class MarkReplacedIn(BaseModel):
    replaced: bool = True


@router.get("/projects/{project_id}/precheck")
async def precheck(project_id: str, is_finished: bool | None = None,
                   signing_mode: str = "unknown",
                   db: Database = Depends(get_db)):
    """存量全书发布预检。is_finished 未传=未确认完结，界面提示确认。"""
    try:
        return ok(serialize(await publish_precheck(
            db, project_id, is_finished=is_finished,
            signing_mode=signing_mode)))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/projects/{project_id}/precheck/report.md")
async def precheck_report(project_id: str, db: Database = Depends(get_db)):
    from fastapi.responses import PlainTextResponse
    try:
        report = await publish_precheck(db, project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    project = await db.col("projects").find_one({"_id": project_id})
    return PlainTextResponse(
        precheck_report_markdown(report, (project or {}).get("name") or ""),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition":
                 "attachment; filename=publish-precheck-report.md"})


@router.get("/projects/{project_id}/signing-checklist")
async def get_signing_checklist(project_id: str,
                                signing_mode: str = "semi_serial",
                                is_finished: bool | None = None,
                                db: Database = Depends(get_db)):
    """签约前清单：模式/字数/封面简介/重复标题/已替换进度汇总。"""
    try:
        return ok(serialize(await signing_checklist(
            db, project_id, signing_mode=signing_mode,
            is_finished=is_finished)))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/projects/{project_id}/meta-candidates")
async def post_meta_candidates(project_id: str,
                               db: Database = Depends(get_db)):
    """生成书名/简介多版本候选+封面提示词，落项目并进发布包。"""
    try:
        result = await generate_meta_candidates(db, project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(result), "书名/简介候选与封面提示词已生成")


@router.post("/projects/{project_id}/fix-duplicate-titles")
async def fix_duplicate_titles(project_id: str,
                               db: Database = Depends(get_db)):
    fixed = await auto_fix_duplicate_titles(db, project_id)
    return ok({"fixed": fixed}, f"已自动改名 {len(fixed)} 章（保留最早章）")


@router.post("/chapters/{chapter_id}/rename-title")
async def rename_title(chapter_id: str, payload: RenameTitleIn,
                       db: Database = Depends(get_db)):
    try:
        chapter = await rename_chapter_title(db, chapter_id, payload.title)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(chapter), "章节已改名")


@router.post("/projects/{project_id}/detemplate/estimate")
async def detemplate_estimate(project_id: str, payload: DetemplateIn,
                              db: Database = Depends(get_db)):
    """去模板化批量润色费用预估（启动前给作者看）。"""
    try:
        return ok(await estimate_detemplate(
            db, project_id, payload.scope, payload.max_rounds,
            model_id=payload.model_id,
            chapter_ids=payload.chapter_ids))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/projects/{project_id}/detemplate/start")
async def detemplate_start(project_id: str, payload: DetemplateIn,
                           db: Database = Depends(get_db)):
    """启动去模板化批量润色：默认全书全改，进度在任务 checkpoint。"""
    try:
        task = await start_detemplate(db, project_id, payload.scope,
                                      payload.max_rounds, payload.cost_cap,
                                      model_id=payload.model_id,
                                      chapter_ids=payload.chapter_ids,
                                      signing_mode=payload.signing_mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(task), "去模板化批量润色已启动，可在发布预检页看进度、暂停/续跑")


@router.post("/projects/{project_id}/detemplate/resume")
async def detemplate_resume(project_id: str, payload: DetemplateIn,
                            db: Database = Depends(get_db)):
    """续跑暂停/僵尸润色任务，应用当前设置（换模型生效）。"""
    try:
        task = await resume_detemplate(
            db, project_id, payload.scope, payload.max_rounds,
            payload.cost_cap, model_id=payload.model_id,
            chapter_ids=payload.chapter_ids,
            signing_mode=payload.signing_mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(task), "润色已续跑，将从断点继续（已应用当前模型设置）")


@router.get("/projects/{project_id}/detemplate/latest")
async def detemplate_latest(project_id: str, db: Database = Depends(get_db)):
    task = await latest_detemplate(db, project_id)
    return ok(serialize(task) if task else None)


@router.get("/projects/{project_id}/detemplate/changed")
async def detemplate_changed(project_id: str,
                             db: Database = Depends(get_db)):
    """润色改动章清单：章号/标题/版本/效果/是否需后台替换/已替换进度。"""
    try:
        return ok(serialize(await changed_chapters(db, project_id)))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/projects/{project_id}/detemplate/changed/download")
async def detemplate_changed_download(project_id: str,
                                      only_unreplaced: bool = False,
                                      include_unchanged: bool = False,
                                      db: Database = Depends(get_db)):
    """导出改动章发布包：默认仅明显改善章，变差章不进包。"""
    try:
        data, filename = await export_changed_package(
            db, project_id, only_unreplaced=only_unreplaced,
            include_unchanged=include_unchanged)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition":
                             f"attachment; filename={filename}"})


@router.get("/chapters/{chapter_id}/detemplate/publish-text")
async def detemplate_publish_text(chapter_id: str,
                                  db: Database = Depends(get_db)):
    """单章润色正文，复制后粘贴到平台后台替换。"""
    try:
        return ok(await chapter_polish_publish_text(db, chapter_id))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/chapters/{chapter_id}/detemplate/mark-replaced")
async def detemplate_mark_replaced(chapter_id: str,
                                   payload: MarkReplacedIn,
                                   db: Database = Depends(get_db)):
    """勾选已在平台后台替换，返回已替换进度。"""
    try:
        result = await mark_chapter_replaced(
            db, chapter_id, payload.replaced)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(result),
              "已标记后台替换完成" if payload.replaced else "已取消替换标记")


@router.post("/chapters/{chapter_id}/detemplate/rollback-original")
async def detemplate_rollback_original(chapter_id: str,
                                       db: Database = Depends(get_db)):
    """变差章一键回滚润色前原版（历史版本不删）。"""
    try:
        result = await rollback_to_original(db, chapter_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(result),
              f"第{result['chapter_number']}章已回滚原版 "
              f"v{result['original_version']}")


@router.post("/chapters/{chapter_id}/rollback-version")
async def rollback_version(chapter_id: str, payload: RollbackVersionIn,
                           db: Database = Depends(get_db)):
    """润色不满意回滚到历史版本（历史不删，已发布章标记待后台替换）。"""
    try:
        chapter = await rollback_chapter_version(
            db, chapter_id, payload.version_number)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(chapter), f"已回滚到 v{payload.version_number}")


@router.post("/prepare")
async def prepare(payload: PrepareIn, db: Database = Depends(get_db)):
    try:
        job = await prepare_publish_job(db, payload.project_id, payload.chapter_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ok(serialize(job), "发布包已生成，记录保持待发布状态（需人工在官方作者后台发布）")


@router.get("/jobs")
async def list_jobs(page: int = 1, page_size: int = 10, project_id: str = "", status: str = "",
                    db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if status:
        q["status"] = status
    total = await db.col("publishing_jobs").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for j in db.col("publishing_jobs").find(q).sort("created_at", -1).skip(skip).limit(limit):
        item = serialize(j)
        p = await db.col("projects").find_one({"_id": j.get("project_id")}, {"name": 1})
        item["project_name"] = (p or {}).get("name", "")
        item["chapter_count"] = len(j.get("chapter_ids") or [])
        items.append(item)
    return ok(paged(items, total, page, page_size))


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, db: Database = Depends(get_db)):
    j = await db.col("publishing_jobs").find_one({"_id": job_id})
    if not j:
        raise HTTPException(status_code=404, detail="发布任务不存在")
    data = serialize(j)
    proj = await db.col("projects").find_one({"_id": j.get("project_id")}, {"volumes": 1})
    vols = project_volumes(proj)
    data["records"] = []
    async for r in db.col("publishing_records").find({"job_id": job_id}).sort("chapter_number", 1):
        item = serialize(r)
        item.update(chapter_volume_fields(vols, r.get("chapter_number")))
        data["records"].append(item)
    return ok(data)


@router.get("/jobs/{job_id}/package")
async def get_package(job_id: str, db: Database = Depends(get_db)):
    j = await db.col("publishing_jobs").find_one({"_id": job_id})
    if not j:
        raise HTTPException(status_code=404, detail="发布任务不存在")
    if not j.get("package_path"):
        raise HTTPException(status_code=404, detail="该任务尚未生成发布包")
    pkg = Path(j["package_path"]).resolve()
    base = config.PACKAGE_DIR.resolve()
    if base not in pkg.parents and pkg != base:
        raise HTTPException(status_code=400, detail="发布包路径不合法")
    if not pkg.exists():
        raise HTTPException(status_code=404, detail="该任务尚未生成发布包")
    files = []
    for f in sorted(pkg.rglob("*")):
        if f.is_file() and f.suffix in (".md", ".json", ".txt"):
            resolved = f.resolve()
            if pkg not in resolved.parents:
                continue  # 符号链接逃逸包目录的文件不列出
            rel = str(f.relative_to(pkg)).replace("\\", "/")
            files.append({"path": rel, "size": f.stat().st_size})
    info = (pkg / "publish_info.md").read_text(encoding="utf-8") if (pkg / "publish_info.md").exists() else ""
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8")) if (pkg / "manifest.json").exists() else {}
    return ok({"files": files, "publish_info": info, "manifest": manifest,
               "meta": j.get("meta") or {}, "checks": j.get("checks") or {}, "note": NO_AUTO_PUBLISH_NOTE})


@router.get("/jobs/{job_id}/download")
async def download_package(job_id: str, db: Database = Depends(get_db)):
    j = await db.col("publishing_jobs").find_one({"_id": job_id})
    if not j:
        raise HTTPException(status_code=404, detail="发布任务不存在")
    gate_errors = await package_download_gate_errors(db, j)
    if gate_errors:
        raise HTTPException(
            status_code=400,
            detail="发布包含确定性门禁硬伤，阻断下载，改稿后重新生成："
                   + "；".join(gate_errors[:10]))
    try:
        zip_path = zip_package(j)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return FileResponse(str(zip_path), filename=zip_path.name, media_type="application/zip")


@router.get("/records")
async def list_records(page: int = 1, page_size: int = 15, project_id: str = "", status: str = "",
                       db: Database = Depends(get_db)):
    q: dict = {}
    if project_id:
        q["project_id"] = project_id
    if status:
        q["status"] = status
    total = await db.col("publishing_records").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for r in db.col("publishing_records").find(q).sort([("created_at", -1), ("chapter_number", 1)]).skip(skip).limit(limit):
        item = serialize(r)
        item["url"] = item.get("external_url")
        item["published_url"] = item.get("external_url")
        p = await db.col("projects").find_one({"_id": r.get("project_id")}, {"name": 1, "volumes": 1})
        item["project_name"] = (p or {}).get("name", "")
        item.update(chapter_volume_fields(project_volumes(p), r.get("chapter_number")))
        items.append(item)
    data = paged(items, total, page, page_size)
    data["status_counts"] = {}
    async for row in db.col("publishing_records").aggregate([{"$match": q}, {"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
        data["status_counts"][row["_id"]] = row["n"]
    return ok(data)


@router.get("/records/{record_id}")
async def get_record(record_id: str, db: Database = Depends(get_db)):
    r = await db.col("publishing_records").find_one({"_id": record_id})
    if not r:
        raise HTTPException(status_code=404, detail="发布记录不存在")
    out = serialize(r)
    out["url"] = out.get("external_url")
    out["published_url"] = out.get("external_url")
    return ok(out)


@router.post("/records/{record_id}/mark-published")
async def mark_record_published(record_id: str, payload: MarkPublishedIn, db: Database = Depends(get_db)):
    raw_url = payload.url or payload.external_url or payload.published_url
    try:
        url = validate_http_url(raw_url or "")
    except ValueError as e:
        raise HTTPException(status_code=400,
                            detail=f"发布链接不合法：{e}")
    data = payload.model_dump()
    data["url"] = url or None
    try:
        r = await mark_published(db, record_id, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    out = serialize(r)
    out["url"] = out.get("external_url")
    out["published_url"] = out.get("external_url")
    return ok(out, "已回填发布结果")


@router.post("/records/{record_id}/mark-failed")
async def mark_record_failed(record_id: str, payload: MarkFailedIn, db: Database = Depends(get_db)):
    try:
        r = await mark_publish_failed(db, record_id, payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return ok(serialize(r), "已记录发布失败原因")


@router.post("/records/{record_id}/attempt-auto")
async def attempt_auto_publish(record_id: str, db: Database = Depends(get_db)):
    rec = await db.col("publishing_records").find_one({"_id": record_id})
    if not rec:
        raise HTTPException(status_code=404, detail="发布记录不存在")
    await deny_auto_publish(db, rec)
    raise HTTPException(status_code=409, detail=NO_AUTO_PUBLISH_NOTE)
