"""发布管理：生成发布包、发布前检查、待发布队列与人工发布结果记录。
平台未提供正式授权的自动发布接口，因此所有发布仅生成完整发布包并停留在 PUBLISH_PENDING。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import zipfile
from pathlib import Path

from . import checks, config
from .agents import publishing_meta_agent
from .db import Database, DuplicateKeyError
from .utils import chapter_heading, count_cjk_words, format_publish_text, iso, new_id, normalize_paragraphs, now, parse_dt, safe_json_dumps, write_text_lf
from .volumes import chapter_volume_fields, project_volumes, volume_display_name

NO_AUTO_PUBLISH_NOTE = ("未获得番茄小说平台正式授权的自动发布接口或操作方式，系统不会模拟登录、绕过验证码或调用非官方接口；"
                        "已生成完整发布包，任务保持待发布状态，请作者在官方作者后台人工发布后再回填发布结果。")


async def _ensure_queue_record(db: Database, project_id: str, job_id: str,
                               chapter_id: str) -> None:
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    await db.col("publishing_records").update_one(
        {"job_id": job_id, "chapter_id": chapter_id},
        {"$setOnInsert": {
            "_id": new_id("pubrec_"), "project_id": project_id, "job_id": job_id,
            "chapter_id": chapter_id,
            "chapter_number": (chapter or {}).get("chapter_number"),
            "chapter_title": (chapter or {}).get("title"),
            "platform": "fanqie", "mode": "manual_export", "status": "PUBLISH_PENDING",
            "published_at": None, "result": None, "failure_reason": None,
            "note": NO_AUTO_PUBLISH_NOTE, "created_at": now(), "updated_at": now()}},
        upsert=True)


async def add_chapter_to_publish_queue(db: Database, project: dict, chapter_id: str, task_id: str | None = None) -> dict:
    """章节定稿后进入发布准备队列（幂等，半成品自动补齐 record）。"""
    key = f"queue:{chapter_id}"
    existing = await db.col("publishing_jobs").find_one({"project_id": project["_id"], "idempotency_key": key})
    if existing:
        await _ensure_queue_record(db, project["_id"], existing["_id"], chapter_id)
        return existing
    job = {
        "_id": new_id("pubjob_"), "project_id": project["_id"], "chapter_ids": [chapter_id],
        "job_type": "chapter_queue", "status": "PUBLISH_PENDING", "mode": "manual_export",
        "package_path": None, "checks": {}, "idempotency_key": key, "task_id": task_id,
        "note": NO_AUTO_PUBLISH_NOTE, "created_at": now(), "updated_at": now(),
    }
    try:
        await db.col("publishing_jobs").insert_one(job)
    except DuplicateKeyError:
        existing = await db.col("publishing_jobs").find_one(
            {"project_id": project["_id"], "idempotency_key": key})
        if not existing:
            raise
        await _ensure_queue_record(db, project["_id"], existing["_id"], chapter_id)
        return existing
    await _ensure_queue_record(db, project["_id"], job["_id"], chapter_id)
    return job


def _title_ok(title: str) -> tuple[bool, str]:
    t = (title or "").strip()
    if len(t) < 2:
        return False, "章节标题过短"
    if len(t) > 40:
        return False, "章节标题过长（>40字）"
    if re.search(r"[<>{}`#*\\]", t):
        return False, "章节标题包含非法符号"
    return True, ""


def _format_ok(content: str, word_count_min: int = 500) -> tuple[bool, list[str]]:
    problems = []
    body = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    if not body or count_cjk_words(body) < max(0, int(word_count_min or 0)):
        problems.append(f"正文内容过短或为空（少于 {word_count_min} 字）")
    if "```" in body:
        problems.append("正文包含 Markdown 代码围栏")
    if re.search(r"(?m)^#{1,6}\s", body):
        problems.append("正文包含 Markdown 标题标记")
    # CRLF 规范化后不判失败（导出统一 LF）
    return (not problems), problems


def _package_fingerprint(chapters: list[dict], volumes: list[dict] | None = None) -> str:
    h = hashlib.sha256()
    h.update(safe_json_dumps(volumes or []).encode())
    for c in sorted(chapters, key=lambda x: x.get("chapter_number") or 0):
        h.update(f"{c['_id']}|{c.get('version_count')}|{c.get('title')}|".encode())
        h.update((c.get("content") or "").encode())
    return h.hexdigest()


async def _compliance_ok(db: Database, chapter: dict, comp: dict | None) -> bool:
    """合规通过判定：版本一致，或当前版本仅经校对修正链从合规版本推进。"""
    if not comp or not (comp.get("passed") or comp.get("auto_selected_pass")):
        return False
    comp_ver = comp.get("version_number")
    cur_ver = chapter.get("version_count")
    if comp_ver == cur_ver:
        return True
    if not isinstance(comp_ver, int) or not isinstance(cur_ver, int) or cur_ver < comp_ver:
        return False
    chain = comp.get("typo_correction_chain") or []
    if chain and chain[-1].get("to_version") == cur_ver:
        return True
    # 存量数据：comp_ver 之后到当前版本的每个版本都是校对修正（或带校对记录的定稿）
    versions = [v async for v in db.col("chapter_versions").find(
        {"chapter_id": chapter["_id"],
         "version_number": {"$gt": comp_ver, "$lte": cur_ver}})]
    if len(versions) != cur_ver - comp_ver:
        return False
    return all(v.get("source") == "typo_correction" or v.get("typo_corrections")
               for v in versions)


_package_locks: dict[str, asyncio.Lock] = {}


def _package_lock(project_id: str) -> asyncio.Lock:
    return _package_locks.setdefault(project_id, asyncio.Lock())


async def _recheck_chapter(db: Database, c: dict) -> list[str]:
    """发布复检：三路审查（质量/原创/合规）针对当前版本通过 + 无未解决错别字。

    版本一致或仅经校对修正链推进才算针对当前版本；typo_unresolved
    非空（校对未解决）阻断发布，防带错别字上线。
    """
    errors: list[str] = []
    n = c.get("chapter_number")
    cur_ver = c.get("version_count")
    rev = await db.col("reviews").find_one(
        {"chapter_id": c["_id"]}, sort=[("created_at", -1)])
    if not rev or not (rev.get("passed") or rev.get("auto_selected_pass")):
        errors.append(f"第{n}章缺少质量审查通过记录")
    elif isinstance(rev.get("version_number"), int) and isinstance(cur_ver, int) \
            and rev["version_number"] > cur_ver:
        errors.append(f"第{n}章质量审查版本与当前版本不一致")
    if rev and rev.get("typo_unresolved") and not rev.get("auto_selected_pass"):
        errors.append(f"第{n}章存在未解决错别字（{len(rev['typo_unresolved'])} 处），请人工校对后再发布")
    ver = await db.col("chapter_versions").find_one(
        {"chapter_id": c["_id"], "version_number": cur_ver}) \
        if isinstance(cur_ver, int) else None
    if ver and ver.get("typo_unresolved") and not (rev and rev.get("auto_selected_pass")):
        errors.append(f"第{n}章当前版本存在未解决错别字，请人工校对后再发布")
    orig = await db.col("originality_checks").find_one(
        {"chapter_id": c["_id"]}, sort=[("created_at", -1)])
    if not orig or not (orig.get("passed") or orig.get("auto_selected_pass")):
        errors.append(f"第{n}章缺少原创性审查通过记录")
    comp = await db.col("compliance_checks").find_one(
        {"_id": c.get("compliance_check_id")}) if c.get("compliance_check_id") else None
    if comp is None:
        comp = await db.col("compliance_checks").find_one(
            {"chapter_id": c["_id"]}, sort=[("created_at", -1)])
    if not await _compliance_ok(db, c, comp):
        errors.append(f"第{n}章缺少针对当前版本的合规通过记录")
    return errors


async def prepare_publish_job(db: Database, project_id: str, chapter_ids: list[str] | None = None,
                              task_id: str | None = None) -> dict:
    """为已定稿章节生成发布包并进入待发布队列。所有检查通过才生成；任何情况下不自动发布。

    同项目并发锁串行化生成，防并发 rmtree/写包互踩。
    """
    async with _package_lock(project_id):
        return await _prepare_publish_job_inner(db, project_id, chapter_ids, task_id)


async def _prepare_publish_job_inner(db: Database, project_id: str,
                                     chapter_ids: list[str] | None = None,
                                     task_id: str | None = None) -> dict:
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    if chapter_ids:
        chapters = [c async for c in db.col("chapters").find(
            {"project_id": project_id, "_id": {"$in": chapter_ids}}).sort("chapter_number", 1)]
    else:
        chapters = [c async for c in db.col("chapters").find(
            {"project_id": project_id, "status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}}
        ).sort("chapter_number", 1)]
    if not chapters:
        raise ValueError("没有可发布的已定稿章节")
    if chapter_ids and len(chapters) != len(set(chapter_ids)):
        raise ValueError("部分章节不存在或不属于该项目")
    if chapter_ids:
        not_final = [c for c in chapters
                     if c.get("status") not in ("ARCHIVED", "PUBLISH_PENDING", "PUBLISHED")]
        if not_final:
            raise ValueError(
                "以下章节未定稿，不能生成发布包：" + "、".join(
                    f"第{c['chapter_number']}章（{c.get('status')}）" for c in not_final))
    key = "job:" + ",".join(sorted(c["_id"] for c in chapters))
    existing = await db.col("publishing_jobs").find_one({"project_id": project_id, "idempotency_key": key})
    fingerprint = _package_fingerprint(chapters, project_volumes(project))
    if existing and existing.get("package_path") and Path(existing["package_path"]).exists() \
            and existing.get("package_fingerprint") == fingerprint:
        # 指纹命中也复检三路+typo：审查结论可能已被人工/后续流程推翻
        _fp_errors: list[str] = []
        for c in chapters:
            _fp_errors += await _recheck_chapter(db, c)
        if _fp_errors:
            raise ValueError("发布前复检未通过：" + "；".join(_fp_errors))
        if Path(existing["package_path"]).is_symlink():
            raise ValueError("发布包路径为符号链接，拒绝使用")
        # 半成品补齐：records 与章节状态（不降级已发布）
        for c in chapters:
            await _ensure_queue_record(db, project_id, existing["_id"], c["_id"])
            await db.col("chapters").update_one(
                {"_id": c["_id"], "status": "ARCHIVED"},
                {"$set": {"status": "PUBLISH_PENDING", "publish_status": "PUBLISH_PENDING",
                          "publish_job_id": existing["_id"], "updated_at": now()}})
        return existing

    settings = await db.get_settings()
    word_min = int(settings.get("word_count_min", 2000) or 0)
    checks_result: dict = {"title": [], "description": {}, "format": [], "duplicate": {}, "compliance": []}
    errors: list[str] = []
    for c in chapters:
        ok, msg = _title_ok(c.get("title", ""))
        checks_result["title"].append({"chapter": c["chapter_number"], "ok": ok, "message": msg})
        if not ok:
            errors.append(f"第{c['chapter_number']}章标题检查失败：{msg}")
        fok, probs = _format_ok(c.get("content", ""), word_min)
        checks_result["format"].append({"chapter": c["chapter_number"], "ok": fok, "problems": probs})
        if not fok:
            errors.append(f"第{c['chapter_number']}章格式检查失败：{'；'.join(probs)}")
        comp = await db.col("compliance_checks").find_one({"_id": c.get("compliance_check_id")}) if c.get("compliance_check_id") else None
        if comp is None:
            comp = await db.col("compliance_checks").find_one(
                {"chapter_id": c["_id"]}, sort=[("created_at", -1)])
        passed_comp = await _compliance_ok(db, c, comp)
        checks_result["compliance"].append({"chapter": c["chapter_number"], "ok": passed_comp,
                                            "check_id": (comp or {}).get("_id"),
                                            "auto_selected": bool(c.get("auto_selected")),
                                            "risk_flags": c.get("publish_risk_flags") or []})
        # 三路复检 + typo_unresolved（合规错误已在复检内，勿重复）
        for _e in await _recheck_chapter(db, c):
            if _e not in errors:
                errors.append(_e)
    # 标题重复检查
    titles = [c.get("title", "") for c in chapters]
    dup_titles = sorted({t for t in titles if titles.count(t) > 1})
    if dup_titles:
        errors.append("存在重复章节标题：" + "、".join(dup_titles))
    # 章节重复检查（8-gram 片段重合）
    max_sim = 0.0
    if len(chapters) > 1:
        import itertools
        shingle_sets = {c["_id"]: checks.shingles(c.get("content", ""), 8) for c in chapters}
        for a, b in itertools.combinations(chapters, 2):
            sim = max(checks.containment(shingle_sets[a["_id"]], shingle_sets[b["_id"]]),
                      checks.containment(shingle_sets[b["_id"]], shingle_sets[a["_id"]]))
            max_sim = max(max_sim, sim)
            if sim >= 0.5:
                errors.append(f"第{a['chapter_number']}章与第{b['chapter_number']}章内容高度重复（{sim:.2f}）")
    checks_result["duplicate"] = {"max_similarity": round(max_sim, 3), "duplicate_titles": dup_titles}

    # 标题/简介检查（使用发布元数据）
    try:
        meta = await publishing_meta_agent(db, project, chapters, task_id=task_id)
    except Exception as e:  # 模型不可用时保留项目原始信息，不阻断发布包生成
        meta = {"title": project.get("name", ""), "description": project.get("description", ""),
                "tags": [project.get("genre", "")] if project.get("genre") else [],
                "checklist": {"title_ok": False, "description_ok": False, "tags_ok": False},
                "notes": f"发布元数据模型生成失败，沿用项目原始信息：{str(e)[:120]}"}
    book_title = str(meta.get("title") or project.get("name") or "").strip()
    book_desc = str(meta.get("description") or project.get("description") or "").strip()
    title_ok = 2 <= len(book_title) <= 30 and not re.search(r"[<>{}`#*\\]", book_title)
    desc_ok = len(book_desc) >= 20
    tags_ok = bool(meta.get("tags"))
    checks_result["description"] = {"title_ok": title_ok, "title": book_title, "description_ok": desc_ok,
                                    "description_length": len(book_desc), "tags_ok": tags_ok, "tags": meta.get("tags", [])}
    if not title_ok:
        errors.append("书名检查失败（长度需 2-30 字且不含非法符号）")
    if not desc_ok:
        errors.append("简介检查失败（至少 20 字）")
    if not tags_ok:
        errors.append("标签检查失败（至少 1 个标签）")
    checks_result["all_passed"] = not errors
    checks_result["errors"] = errors
    if errors:
        raise ValueError("发布前检查未通过：" + "；".join(errors))

    job_id = existing["_id"] if existing else new_id("pubjob_")
    pkg_dir = config.PACKAGE_DIR / project_id / job_id
    # symlink 校验：包目录任一层为符号链接则拒绝（防写穿到包外）
    for _part in (config.PACKAGE_DIR / project_id, pkg_dir):
        if _part.is_symlink():
            raise ValueError("发布包路径包含符号链接，拒绝生成")
    if pkg_dir.exists():
        shutil.rmtree(pkg_dir)
    (pkg_dir / "chapters").mkdir(parents=True, exist_ok=True)
    manifest_chapters = []
    for c in chapters:
        fname = f"chapter_{int(c['chapter_number']):04d}_{re.sub(r'[\\\\/:*?\"<>|\\s]+', '_', c.get('title') or 'untitled')[:30]}.txt"
        # 发布包 txt 用规范化段落（段间空行），粘贴到番茄后台不丢段落
        write_text_lf(pkg_dir / "chapters" / fname,
                      format_publish_text(c.get("title", ""), c.get("content", ""), c["chapter_number"]))
        write_text_lf(pkg_dir / "chapters" / f"chapter_{int(c['chapter_number']):04d}.md",
                      f"# {chapter_heading(c['chapter_number'], c.get('title', ''))}\n\n{normalize_paragraphs(c.get('content', ''))}\n")
        vf = chapter_volume_fields(project_volumes(project), c["chapter_number"])
        manifest_chapters.append({"chapter_id": c["_id"], "chapter_number": c["chapter_number"],
                                  "title": c.get("title"), "file": f"chapters/{fname}",
                                  "word_count": c.get("word_count"), "version": c.get("version_count"),
                                  "volume_number": vf["volume_number"],
                                  "volume_title": vf["volume_title"],
                                  "volume_display_name": vf["volume_display_name"]})
    volumes_summary = []
    for v in project_volumes(project):
        in_vol = [mc for mc in manifest_chapters if mc["volume_number"] == v["number"]]
        volumes_summary.append({**v, "display_name": volume_display_name(v),
                                "chapter_numbers": [mc["chapter_number"] for mc in in_vol]})
    ungrouped = [mc["chapter_number"] for mc in manifest_chapters if not mc["volume_number"]]
    if ungrouped:
        volumes_summary.append({"number": None, "title": "", "start_chapter": None,
                                "end_chapter": None, "summary": "",
                                "display_name": "未分卷", "chapter_numbers": ungrouped})
    meta_attribution = meta.pop("_model_attribution", None)
    publish_meta = {"title": book_title, "description": book_desc, "tags": meta.get("tags", []),
                    "meta_attribution": meta_attribution,
                    "volumes": volumes_summary,
                    "genre": project.get("genre", ""), "platform": "番茄小说", "publish_mode": "manual_export",
                    "note": NO_AUTO_PUBLISH_NOTE, "chapters": manifest_chapters,
                    "checks": checks_result, "generated_at": iso(now())}
    (pkg_dir / "meta.json").write_text(safe_json_dumps(publish_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    info_md = [f"# 《{book_title}》发布包", "", f"- 题材：{project.get('genre', '')}", f"- 标签：{'、'.join(meta.get('tags', []))}",
               f"- 平台：番茄小说（人工发布）", f"- 生成时间：{iso(now())}", "", "## 简介", "", book_desc, "",
               f"> {NO_AUTO_PUBLISH_NOTE}", "", "## 章节列表（按卷分组）", ""]
    for vs in volumes_summary:
        rng = ""
        if vs.get("start_chapter"):
            rng = f"（第{vs['start_chapter']}-{vs['end_chapter'] or '…'}章）"
        info_md += [f"### {vs['display_name']}{rng}", ""]
        if vs.get("title"):
            info_md.append(f"- 卷名（番茄后台建卷填）：{vs['title']}")
        for mc in [m for m in manifest_chapters
                   if (m["volume_number"] or None) == (vs["number"] or None)]:
            info_md.append(f"- {chapter_heading(mc['chapter_number'], mc['title'] or '')}（{mc['word_count']} 字，v{mc['version']}） -> {mc['file']}")
            _ch = next((c for c in chapters if c["chapter_number"] == mc["chapter_number"]), {})
            if _ch.get("auto_selected"):
                info_md.append(f"  - ⚠️ 返工上限自动选优通过（v{_ch['auto_selected'].get('version_number')}，"
                               f"{_ch['auto_selected'].get('total')} 分）；风险留痕："
                               f"{'；'.join(_ch.get('publish_risk_flags') or ['无'])}")
        info_md.append("")
    (pkg_dir / "publish_info.md").write_text("\n".join(info_md), encoding="utf-8")
    manifest = {"job_id": job_id, "project_id": project_id, "project_name": project.get("name"),
                "meta_attribution": meta_attribution,
                "book_title": book_title, "created_at": iso(now()), "volumes": volumes_summary,
                "chapters": manifest_chapters,
                "checks": checks_result, "mode": "manual_export"}
    (pkg_dir / "manifest.json").write_text(safe_json_dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    job_doc = {
        "_id": job_id, "project_id": project_id, "chapter_ids": [c["_id"] for c in chapters],
        "job_type": "publish_package", "status": "PUBLISH_PENDING", "mode": "manual_export",
        "package_path": str(pkg_dir), "package_fingerprint": fingerprint,
        "checks": checks_result, "meta": publish_meta,
        "idempotency_key": key, "task_id": task_id, "note": NO_AUTO_PUBLISH_NOTE,
        "created_at": existing["created_at"] if existing else now(), "updated_at": now(),
    }
    await db.col("publishing_jobs").replace_one({"_id": job_id}, job_doc, upsert=True)
    for c in chapters:
        _rec = await db.col("publishing_records").find_one(
            {"job_id": job_id, "chapter_id": c["_id"]}, {"status": 1})
        if _rec and _rec.get("status") == "PUBLISHED":
            pass  # 已发布记录不覆盖、不撞唯一索引
        else:
            await db.col("publishing_records").update_one(
            {"job_id": job_id, "chapter_id": c["_id"], "status": {"$ne": "PUBLISHED"}},
            {"$set": {"chapter_number": c["chapter_number"], "chapter_title": c.get("title"),
                      "project_id": project_id, "platform": "fanqie", "mode": "manual_export",
                      "status": "PUBLISH_PENDING", "note": NO_AUTO_PUBLISH_NOTE, "updated_at": now()},
             "$setOnInsert": {"_id": new_id("pubrec_"), "job_id": job_id, "chapter_id": c["_id"],
                              "published_at": None, "result": None, "failure_reason": None, "created_at": now()}},
            upsert=True)
        await db.col("chapters").update_one(
            {"_id": c["_id"], "status": {"$ne": "PUBLISHED"}}, {"$set": {
            "publish_status": "PUBLISH_PENDING", "publish_job_id": job_id,
            "status": "PUBLISH_PENDING" if c.get("status") == "ARCHIVED" else c.get("status"), "updated_at": now()}})
    await db.log("publishing", f"生成发布包（{len(chapters)}章），状态待发布，等待人工发布",
                 project_id=project_id, job_id=job_id)
    return await db.col("publishing_jobs").find_one({"_id": job_id})


def zip_package(job: dict) -> Path:
    raw_pkg = Path(job.get("package_path") or "")
    if raw_pkg.is_symlink():
        raise ValueError("发布包路径为符号链接，拒绝打包")
    pkg = raw_pkg.resolve()
    base = config.PACKAGE_DIR.resolve()
    if base not in pkg.parents and pkg != base:
        raise ValueError("发布包路径不合法")
    if not pkg.exists():
        raise ValueError("发布包目录不存在，请先生成发布包")
    zip_path = pkg.with_suffix(".zip")
    stale = zip_path.exists() and any(
        f.is_file() and f.stat().st_mtime > zip_path.stat().st_mtime
        for f in pkg.rglob("*"))
    if not zip_path.exists() or stale:
        tmp = zip_path.with_suffix(f".zip.tmp{new_id()[:6]}")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in pkg.rglob("*"):
                if f.is_symlink():
                    continue  # 不跟随符号链接打包包外文件
                if f.is_file():
                    zf.write(f, f.relative_to(pkg.parent))
        tmp.replace(zip_path)
    return zip_path


async def mark_published(db: Database, record_id: str, payload: dict) -> dict:
    rec = await db.col("publishing_records").find_one({"_id": record_id})
    if not rec:
        raise ValueError("发布记录不存在")
    if rec.get("status") == "PUBLISHED":
        raise ValueError("该记录已标记为已发布，不能重复发布")
    # 标记发布前复检三路+typo：结论被推翻/校对未解决时不得标记已发布
    _chapter = await db.col("chapters").find_one({"_id": rec.get("chapter_id")})
    if _chapter is not None:
        _errors = await _recheck_chapter(db, _chapter)
        if _errors:
            raise ValueError("标记发布前复检未通过：" + "；".join(_errors))
    when = parse_dt(payload.get("published_at")) or now()
    res = await db.col("publishing_records").update_one(
        {"_id": record_id, "status": {"$ne": "PUBLISHED"}}, {"$set": {
        "status": "PUBLISHED", "published_at": when, "result": payload.get("result") or "人工在官方作者后台发布成功",
        "failure_reason": None, "external_url": payload.get("url"), "updated_at": now()}})
    if res.matched_count == 0:
        raise ValueError("该记录已标记为已发布，不能重复发布")
    chapter = await db.col("chapters").find_one({"_id": rec["chapter_id"]})
    if chapter and chapter.get("status") in ("PUBLISH_PENDING", "ARCHIVED", "PUBLISHED"):
        await db.col("chapters").update_one({"_id": rec["chapter_id"]}, {"$set": {
            "status": "PUBLISHED", "publish_status": "PUBLISHED", "published_at": when, "updated_at": now()}})
        task = await db.col("agent_tasks").find_one({"project_id": rec["project_id"], "task_type": "write_chapter",
                                                      "payload.chapter_number": chapter.get("chapter_number")})
        if task and task.get("status") == "PUBLISH_PENDING":
            await db.transition_task(task, "PUBLISHED", "人工发布完成，回填发布结果")
    # 若任务内全部记录已发布，更新任务状态
    job = await db.col("publishing_jobs").find_one({"_id": rec.get("job_id")})
    if job:
        remaining = await db.col("publishing_records").count_documents({"job_id": rec["job_id"], "status": {"$ne": "PUBLISHED"}})
        if remaining == 0:
            await db.col("publishing_jobs").update_one({"_id": rec["job_id"]}, {"$set": {"status": "PUBLISHED", "updated_at": now()}})
    await db.log("publishing", f"回填发布结果：第{rec.get('chapter_number')}章已发布", project_id=rec["project_id"],
                 record_id=record_id)
    return await db.col("publishing_records").find_one({"_id": record_id})


async def mark_publish_failed(db: Database, record_id: str, payload: dict) -> dict:
    rec = await db.col("publishing_records").find_one({"_id": record_id})
    if not rec:
        raise ValueError("发布记录不存在")
    if rec.get("status") == "PUBLISHED":
        raise ValueError("已发布记录不能标记为发布失败")
    res = await db.col("publishing_records").update_one(
        {"_id": record_id, "status": {"$ne": "PUBLISHED"}}, {"$set": {
        "status": "FAILED", "failure_reason": payload.get("failure_reason") or "未说明的发布失败原因",
        "result": payload.get("result"), "updated_at": now()}})
    if res.matched_count == 0:
        raise ValueError("已发布记录不能标记为发布失败")
    await db.col("chapters").update_one(
        {"_id": rec["chapter_id"], "status": {"$ne": "PUBLISHED"}}, {"$set": {
        "publish_status": "FAILED", "updated_at": now()}})
    await db.log("publishing", f"记录发布失败：第{rec.get('chapter_number')}章 {payload.get('failure_reason', '')}",
                 level="WARNING", project_id=rec["project_id"], record_id=record_id)
    return await db.col("publishing_records").find_one({"_id": record_id})


async def deny_auto_publish(db: Database, record: dict) -> None:
    await db.log("publishing_denied", "拒绝自动发布请求：无平台正式授权，仅支持人工发布后回填结果",
                 level="WARNING", project_id=record.get("project_id"), record_id=record.get("_id"))
