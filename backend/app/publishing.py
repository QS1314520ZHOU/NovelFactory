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

from . import checks, config, platform_precheck
from .agents import publishing_meta_agent
from .db import Database, DuplicateKeyError
from .utils import chapter_heading, count_cjk_words, format_publish_text, iso, new_id, normalize_paragraphs, now, parse_dt, safe_json_dumps, write_text_lf
from .volumes import chapter_volume_fields, project_volumes, volume_display_name

AI_DECLARATION_NOTE = ("AI生成声明（法规要求）：本作品含AI生成内容，"
                       "《人工智能生成合成内容标识办法》（2025-09-01施行）要求发布时主动声明"
                       "并使用平台提供的标识功能，不得隐匿或删除标识；"
                       "请在番茄作者后台发布时按平台方式如实声明。")
NO_AUTO_PUBLISH_NOTE = ("未获得番茄小说平台正式授权的自动发布接口或操作方式，系统不会模拟登录、绕过验证码或调用非官方接口；"
                        "已生成完整发布包，任务保持待发布状态，请作者在官方作者后台人工发布后再回填发布结果。"
                        + AI_DECLARATION_NOTE)


def normalize_meta_candidates(meta: dict, project: dict) -> dict:
    """书名/简介多版本候选 + 封面提示词归一化。

    模型没给候选时用首选书名/简介兜底成单候选并如实标注来源，
    封面提示词缺失时按书名/题材拼模板，不编造剧情细节。
    """
    title = str(meta.get("title") or project.get("name") or "").strip()
    desc = str(meta.get("description")
               or project.get("description") or "").strip()

    def _clean(values, fallback, limit):
        out = []
        for v in values or []:
            text = str(v or "").strip()
            if text and text not in out:
                out.append(text)
        if fallback and fallback not in out:
            out.insert(0, fallback)
        return out[:limit]

    titles = _clean(meta.get("title_candidates"), title, 5)
    descs = _clean(meta.get("description_candidates"), desc, 3)
    cover = str(meta.get("cover_prompt") or "").strip()
    if not cover:
        genre = str(project.get("genre") or "网文")
        cover = (f"番茄小说竖版封面（3:4），{genre}题材，画面中央是主角"
                 f"半身形象与标志性场景，配色鲜明对比强，顶部预留书名"
                 f"大字排版区，书名《{title}》用粗体醒目字体，底部小字"
                 "作者名；无水印、无多余文字、人物面部清晰。")
    negative = str(meta.get("cover_negative_prompt") or "").strip() or \
        "水印、多余文字、畸形手、多指、面部扭曲、低清晰度、边框"
    return {"title": title, "description": desc,
            "tags": meta.get("tags") or [],
            "title_candidates": titles,
            "description_candidates": descs,
            "cover_prompt": cover,
            "cover_negative_prompt": negative,
            "candidates_source": ("模型生成" if len(titles) > 1
                                  or len(descs) > 1 else "首选兜底")}


async def generate_meta_candidates(db: Database, project_id: str) -> dict:
    """生成书名/简介候选+封面提示词并落项目，供发布包与签约清单用。"""
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    chapters = await _all_chapters(db, project_id)
    meta = await publishing_meta_agent(db, project, chapters)
    attribution = meta.pop("_model_attribution", None)
    candidates = normalize_meta_candidates(meta, project)
    candidates["model_attribution"] = attribution
    candidates["generated_at"] = now()
    await db.col("projects").update_one(
        {"_id": project_id},
        {"$set": {"publish_meta_candidates": candidates,
                  "updated_at": now()}})
    return candidates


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
    # 合规是平台红线：auto_selected_pass（存量自动放行标记）不算通过
    if not comp or not comp.get("passed"):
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


class _CrossProcessPackageLock:
    """跨进程发布包锁（system_settings 锁文档+过期+心跳）：多进程同时
    生成同项目发布包时串行化，防目录互踩。等待上限 180 秒。"""

    def __init__(self, db: Database, project_id: str):
        self.db, self.project_id = db, project_id
        self.owner = new_id("pkglock_")
        self._hb: asyncio.Task | None = None

    async def __aenter__(self):
        from datetime import timedelta as _td
        lock_id = f"__package_lock__:{self.project_id}"
        self._lock_id = lock_id
        waited = 0.0
        while True:
            doc = {"_id": lock_id, "owner": self.owner,
                   "expires_at": now() + _td(seconds=120), "updated_at": now()}
            try:
                await self.db.db["system_settings"].insert_one(doc)
                break
            except DuplicateKeyError:
                res = await self.db.db["system_settings"].find_one_and_update(
                    {"_id": lock_id, "expires_at": {"$lt": now()}},
                    {"$set": {"owner": self.owner,
                              "expires_at": now() + _td(seconds=120),
                              "updated_at": now()}})
                if res:
                    break
            if waited >= 180:
                raise ValueError("发布包正在其他进程生成，请稍后再试")
            await asyncio.sleep(0.5)
            waited += 0.5

        async def _hb():
            while True:
                await asyncio.sleep(40)
                try:
                    await self.db.db["system_settings"].update_one(
                        {"_id": lock_id, "owner": self.owner},
                        {"$set": {"expires_at": now() + _td(seconds=120),
                                  "updated_at": now()}})
                except Exception:
                    pass
        self._hb = asyncio.create_task(_hb())
        return self

    async def __aexit__(self, *exc):
        if self._hb:
            self._hb.cancel()
            try:
                await self._hb
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.db.db["system_settings"].delete_one(
                {"_id": self._lock_id, "owner": self.owner})
        except Exception:
            pass
        return False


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
        errors.append(f"第{n}章合规未通过（平台红线），阻断发布包："
                      "须改稿并复审通过后才能生成发布包")
    # 确定性门禁复检：审查通过后正文被改/存量硬伤（英文整句等）不放行
    for issue in checks.chapter_gate_issues(c.get("content") or "",
                                            c.get("title") or ""):
        if issue.get("severity") in ("major", "critical"):
            errors.append(f"第{n}章{issue['type']}：{issue['evidence']}")
    return errors


async def _all_chapters(db: Database, project_id: str) -> list[dict]:
    chapters = [c async for c in db.col("chapters").find(
        {"project_id": project_id}).sort("chapter_number", 1)]
    # 重复标题改名后缀要写本章实际进展：章节摘要/事件为空时
    # 从章节计划补目标/关键事件/场景，不编造。
    plans = {p.get("chapter_number"): p async for p in
             db.col("chapter_plans").find({"project_id": project_id})}
    for c in chapters:
        plan = plans.get(c.get("chapter_number")) or {}
        for field in ("goal", "key_events", "scenes", "ending_hook"):
            if not c.get(field) and plan.get(field):
                c[field] = plan[field]
        if not c.get("summary") and plan.get("summary"):
            c["summary"] = plan["summary"]
    return chapters


async def rename_chapter_title(db: Database, chapter_id: str,
                               new_title: str, *, reason: str = "") -> dict:
    """一键改名：更新章节与当前版本标题并留痕（已发布章不改）。"""
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    if not chapter:
        raise ValueError("章节不存在")
    if chapter.get("status") == "PUBLISHED":
        raise ValueError("已发布章节不能改名，请在平台后台处理")
    new_title = (new_title or "").strip()
    ok, msg = _title_ok(new_title)
    if not ok:
        raise ValueError(msg)
    others = [c async for c in db.col("chapters").find(
        {"project_id": chapter["project_id"], "_id": {"$ne": chapter_id}})]
    if any(checks.normalize_chapter_title(c.get("title") or "") ==
           checks.normalize_chapter_title(new_title) for c in others):
        raise ValueError("新标题与全书其他章节仍重复")
    old = chapter.get("title") or ""
    trace = {"old_title": old, "new_title": new_title,
             "reason": reason or "人工改名", "at": iso(now())}
    await db.col("chapters").update_one(
        {"_id": chapter_id},
        {"$set": {"title": new_title, "updated_at": now()},
         "$push": {"title_rename_history": trace}})
    if isinstance(chapter.get("version_count"), int):
        await db.col("chapter_versions").update_one(
            {"chapter_id": chapter_id,
             "version_number": chapter["version_count"]},
            {"$set": {"title": new_title},
             "$push": {"title_rename_history": trace}})
    await db.log("publishing",
                 f"第{chapter.get('chapter_number')}章改名：《{old}》→《{new_title}》",
                 project_id=chapter["project_id"], chapter_id=chapter_id)
    return {**chapter, "title": new_title, "title_rename_history":
            (chapter.get("title_rename_history") or []) + [trace]}


async def auto_fix_duplicate_titles(db: Database, project_id: str,
                                    only_chapter_ids: set | None = None) -> list[dict]:
    """全书重复标题自动改名：保留最早章，后续未发布章按内容重拟并留痕。"""
    chapters = await _all_chapters(db, project_id)
    fixed = []
    for group in checks.duplicate_title_groups(chapters):
        for sug in group["rename_suggestions"]:
            if only_chapter_ids is not None and \
                    sug["chapter_id"] not in only_chapter_ids:
                continue
            chapter = next(c for c in chapters
                           if c["_id"] == sug["chapter_id"])
            if chapter.get("status") == "PUBLISHED":
                continue
            renamed = await rename_chapter_title(
                db, sug["chapter_id"], sug["suggested_title"],
                reason=f"与第{group['keep_chapter']}章标题重复，发布前自动改名")
            chapter["title"] = renamed["title"]
            fixed.append({"chapter_number": sug["chapter_number"],
                          "old_title": sug["old_title"],
                          "new_title": sug["suggested_title"],
                          "duplicate_with": group["keep_chapter"]})
    return fixed


def precheck_conclusion(hard_passed: bool, readiness: dict | None,
                        hard_issue_count: int = 0) -> dict:
    """预检总标题：硬伤与签约就绪度分开说，非绿绝不显示「预检通过」。

    all_passed 旧口径只看硬错误，签约黄/红灯时界面仍显「预检通过」，
    误导作者以为没问题（2026-12-31 实证）。总标题以就绪度为准；
    有硬伤必红且标题带硬伤处数，就绪度分数不含门禁扣分，
    不能只看分数以为没变化（2027-01-03）。
    """
    readiness = readiness or {}
    level = readiness.get("level") or "red"
    score = readiness.get("score", 0)
    label = readiness.get("label") or "未就绪"
    if not hard_passed:
        hard_note = f"硬伤{hard_issue_count}处，" if hard_issue_count else ""
        return {"level": "red",
                "title": f"预检未通过：{hard_note}有硬伤不合格项，签约就绪度"
                         f"{'绿' if level == 'green' else '黄' if level == 'yellow' else '红'}灯"
                         f"（{score}分，{label}；分数不含硬伤扣分）",
                "all_passed": False}
    if level == "yellow":
        return {"level": "yellow",
                "title": f"硬伤检查通过，但签约就绪度黄灯（{score}分，{label}）："
                         "改完再申请，别浪费签约机会",
                "all_passed": False}
    if level != "green":
        return {"level": "red",
                "title": f"硬伤检查通过，但签约就绪度红灯（{score}分，{label}）："
                         "别申请，先按修改清单整改",
                "all_passed": False}
    return {"level": "green",
            "title": f"硬伤检查通过，文本风险指标绿灯（{score}分，{label}；非官方评分，不保证过审）",
            "all_passed": True}


def _chapter_event_text(chapter: dict) -> str:
    """章节摘要/关键事件拼成短文本，供被捕/获释状态推进（不拼全文）。"""
    parts: list[str] = []

    def push(v):
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
        elif isinstance(v, dict):
            for k in ("event", "summary", "description", "title"):
                if v.get(k):
                    parts.append(str(v[k]))
        elif isinstance(v, (list, tuple)):
            for item in v:
                push(item)

    push(chapter.get("summary"))
    push(chapter.get("key_events"))
    push(chapter.get("events"))
    return "。".join(parts)


def _character_continuity_scan(all_chapters: list[dict],
                               target_ids: set,
                               character_names: list[str]) -> tuple[list[dict], list[str]]:
    """人物被捕复活跨章扫描：按章序逐章推进羁押状态后检自由行动。

    人物名来自 characters 集合；状态不取 current_state（那是全书
    最新状态，套到早期章会误报/漏报），而是逐章从正文与摘要/关键
    事件的被捕/获释事件推进，最新事件决定当前状态。每章只对正文
    出现的人物调用 detect_contradictions，事实只传当前羁押者一条
    合成事实，避免 O(n²) 全文拼接（83 章可接受）。
    返回 (硬伤清单条目, 待语义复审行)，只报 target 章。
    """
    hard: list[dict] = []
    review: list[str] = []
    detained: dict[str, int] = {}  # 人名 -> 被捕章号
    for chapter in all_chapters:
        content = chapter.get("content") or ""
        number = chapter.get("chapter_number")
        present = [n for n in character_names if n in content]
        if present and chapter["_id"] in target_ids:
            ctx = {
                "characters": [{"name": n, "condition": "正常"}
                               for n in present],
                "facts": [f"{n}已被逮捕羁押（第{detained[n]}章）"
                          for n in present if n in detained],
            }
            for issue in checks.detect_contradictions(content, ctx):
                row = (f"第{number}章{issue['type']}："
                       f"{issue['evidence']}")
                if issue.get("severity") in ("major", "critical"):
                    hard.append({
                        "chapter_number": number,
                        "chapter_id": chapter["_id"],
                        "type": issue["type"], "kind": "character_continuity",
                        "severity": issue["severity"],
                        "evidence": issue["evidence"],
                        "location": issue.get("location") or "",
                        "suggestion": issue.get("suggestion") or ""})
                elif issue.get("needs_semantic_review"):
                    review.append(row)
        # 本章事件推进状态（正文优先，摘要/关键事件补充正文未写明的）
        event_text = _chapter_event_text(chapter)
        for name in character_names:
            if name not in content and name not in event_text:
                continue
            events = checks.custody_release_events(content, name)
            if not events and event_text:
                events = checks.custody_release_events(event_text, name)
            if not events:
                continue
            if events[-1][1] == "custody":
                detained[name] = number
            else:
                detained.pop(name, None)
    return hard, review


async def publish_precheck(db: Database, project_id: str,
                           chapter_ids: list[str] | None = None,
                           is_finished: bool | None = None,
                           signing_mode: str = "unknown") -> dict:
    """发布预检清单：全书扫描，不合格项明确列出不静默放行。

    全书扫描扫全部有正文的章节，不限状态（旧口径只扫
    ARCHIVED/PUBLISH_PENDING/PUBLISHED，APPROVED 等状态整批漏扫，
    2027-01-03 修复）；chapter_ids 指定时按指定扫。无缓存：
    每次调用全量重算，结果带 scanned_at/gate_version 可确认新旧。
    """
    scanned_at = iso(now())
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    all_chapters = await _all_chapters(db, project_id)
    if chapter_ids:
        targets = [c for c in all_chapters if c["_id"] in set(chapter_ids)]
    else:
        targets = [c for c in all_chapters
                   if (c.get("content") or "").strip()]
    settings = await db.get_settings()
    word_min = int(settings.get("word_count_min", 2000) or 0)
    items: list[dict] = []

    def add(key, label, ok, detail, level="error"):
        items.append({"key": key, "label": label, "ok": bool(ok),
                      "level": level if not ok else "ok", "detail": detail})

    groups = checks.duplicate_title_groups(all_chapters)
    add("duplicate_titles", "章节标题全书唯一", not groups,
        "无重复标题" if not groups else "；".join(
            f"《{g['title']}》第{g['keep_chapter']}章保留，"
            + "、".join(f"第{s['chapter_number']}章建议改《{s['suggested_title']}》"
                        for s in g["rename_suggestions"]) for g in groups))
    nums = [c.get("chapter_number") for c in targets]
    dup_nums = sorted({n for n in nums if nums.count(n) > 1})
    add("chapter_numbers_unique", "章号无重号", not dup_nums,
        "无重号" if not dup_nums else f"重号章节：{dup_nums}")
    gaps = []
    if nums:
        present = {c.get("chapter_number") for c in all_chapters}
        gaps = [n for n in range(min(nums), max(nums) + 1)
                if n not in present]
    add("chapter_numbers_continuous", "章号连续无跳号", not gaps,
        "章号连续" if not gaps else f"缺失章节号：{gaps}", level="warning")
    vols = project_volumes(project)
    ungrouped = [c["chapter_number"] for c in targets
                 if not chapter_volume_fields(vols, c["chapter_number"])
                 ["volume_number"]]
    add("volume_assignment", "分卷归属正确", not ungrouped,
        "全部章节已归卷" if not ungrouped else f"未归卷章节：{ungrouped}",
        level="warning")
    short = [c["chapter_number"] for c in targets
             if count_cjk_words(c.get("content") or "") < word_min]
    add("word_count", f"字数达标（≥{word_min}）", not short,
        "全部达标" if not short else f"字数不足章节：{short}")
    typo_rows, opening_rows, format_rows = [], [], []
    for c in targets:
        typos = [i for i in checks.check_typos(c.get("content") or "")
                 if i.get("severity") in ("major", "critical")]
        if typos:
            typo_rows.append(f"第{c['chapter_number']}章{len(typos)}处")
        opening = [i for i in checks.check_opening_completeness(
            c.get("content") or "") if i.get("severity") == "major"]
        if opening:
            opening_rows.append(f"第{c['chapter_number']}章首句不完整")
        fok, probs = _format_ok(c.get("content") or "", 0)
        if not fok:
            format_rows.append(f"第{c['chapter_number']}章：{'；'.join(probs)}")
    add("typos", "错别字检查", not typo_rows,
        "无严重错别字" if not typo_rows else "、".join(typo_rows),
        level="warning")
    add("opening", "首句完整", not opening_rows,
        "首句完整" if not opening_rows else "、".join(opening_rows))
    add("paragraph_format", "段落格式", not format_rows,
        "格式正常" if not format_rows else "；".join(format_rows))
    # 确定性门禁硬阻断：英文整句/首行重复标题/金额尺度/标题金融词扎堆/
    # 对白过载；语义项单列待复审，不假装确定性判定。
    # hard_issues 结构化清单（章号/类型/证据/建议）供前端置顶逐条显示，
    # 不再只埋在检查卡片 detail 拼接串里（2027-01-03）。
    gate_rows, review_rows = [], []
    hard_issues: list[dict] = []
    for c in targets:
        for issue in checks.chapter_gate_issues(
                c.get("content") or "", c.get("title") or ""):
            row = (f"第{c['chapter_number']}章{issue['type']}："
                   f"{issue['evidence']}")
            if issue.get("severity") in ("major", "critical"):
                gate_rows.append(row)
                hard_issues.append({
                    "chapter_number": c["chapter_number"],
                    "chapter_id": c["_id"], "type": issue["type"],
                    "kind": "deterministic_gate",
                    "severity": issue["severity"],
                    "evidence": issue["evidence"],
                    "location": issue.get("location") or "",
                    "suggestion": issue.get("suggestion") or ""})
            elif issue.get("needs_semantic_review"):
                review_rows.append(row)
    add("deterministic_gate", "确定性门禁（英文/标题/金额/对白）",
        not gate_rows,
        "无英文整句、首行重复标题、金额尺度、标题扎堆、对白过载硬伤"
        if not gate_rows else "；".join(gate_rows[:20]))
    event_groups = checks.duplicate_event_groups(all_chapters)
    hard_groups = [g for g in event_groups if g["hard"]]
    add("duplicate_event_groups", "重复事件组", not hard_groups,
        "未见重复事件组" if not hard_groups else "；".join(
            g["note"] for g in hard_groups[:10]))
    for g in hard_groups:
        hard_issues.append({
            "chapter_number": g["chapters"][-1], "chapters": g["chapters"],
            "type": "重复事件组", "kind": "duplicate_event_group",
            "severity": "major", "evidence": g["note"],
            "location": "跨章事件",
            "suggestion": "保留最早一章事件线，后续章改事件推进/冲突对象/"
                          "结局走向，删同事件重演段落，再重新审查"})
    for g in event_groups:
        if g.get("needs_semantic_review"):
            review_rows.append(g["note"])
    # 人物被捕复活跨章扫描：人物名取 characters 集合，逐章推进羁押
    # 状态；无人物档案如实标未检/待复审，不假装通过
    character_docs = [c async for c in db.col("characters").find(
        {"project_id": project_id})]
    character_names = list(dict.fromkeys(
        str(c.get("name") or "").strip() for c in character_docs
        if str(c.get("name") or "").strip()))
    if character_names:
        continuity_hard, continuity_review = _character_continuity_scan(
            all_chapters, {c["_id"] for c in targets}, character_names)
        hard_issues.extend(continuity_hard)
        review_rows.extend(continuity_review)
        character_scan = {
            "status": "checked", "character_count": len(character_names),
            "note": f"已按 {len(character_names)} 个人物档案逐章推进"
                    "被捕/获释状态扫描人物复活"}
        add("character_continuity", "人物一致性（被捕复活等）",
            not continuity_hard,
            "未见被捕后无获释交代自由行动" if not continuity_hard else
            "；".join(f"第{i['chapter_number']}章{i['type']}：{i['evidence']}"
                      for i in continuity_hard[:20]))
    else:
        character_scan = {
            "status": "not_checked", "character_count": 0,
            "note": "无人物档案，人物被捕复活未检（待复审），"
                    "不能据此认为人物一致性通过"}
        add("character_continuity", "人物一致性（被捕复活等）", False,
            character_scan["note"], level="warning")
    add("semantic_review_pending", "待语义复审（确定性检查不能判定）",
        not review_rows,
        "无待语义复审项" if not review_rows else "；".join(review_rows[:20]),
        level="warning")
    pairs = checks.plot_repeat_pairs(all_chapters)
    hard_pairs = [p for p in pairs if p["similarity"] >= 0.5]
    add("plot_repeat", "情节重复检测", not pairs,
        "未见明显重复情节" if not pairs else "；".join(
            p["note"] for p in pairs[:10]),
        level="error" if hard_pairs else "warning")
    for p in hard_pairs:
        hard_issues.append({
            "chapter_number": p["chapter_b"],
            "chapters": [p["chapter_a"], p["chapter_b"]],
            "type": "情节重复", "kind": "plot_repeat",
            "severity": "major", "evidence": p["note"],
            "location": "跨章情节",
            "suggestion": f"保留第{p['chapter_a']}章事件线；"
                          f"第{p['chapter_b']}章改事件推进：换冲突对象/"
                          "揭露新信息/改变结局走向，再重新审查"})
    hard_issues.sort(key=lambda i: (i.get("chapter_number") or 0,
                                    i.get("type") or ""))
    errors = [i for i in items if not i["ok"] and i["level"] == "error"]
    warnings = [i for i in items if not i["ok"] and i["level"] == "warning"]
    # 存量修复提示：每处具体保留哪章、改哪章、情节怎么改
    repairs: list[dict] = []
    by_number = {c.get("chapter_number"): c for c in all_chapters}
    for g in groups:
        for sug in g["rename_suggestions"]:
            ch = by_number.get(sug["chapter_number"]) or {}
            published = ch.get("status") == "PUBLISHED"
            repairs.append({
                "kind": "duplicate_title",
                "chapter_number": sug["chapter_number"],
                "detail": f"保留第{g['keep_chapter']}章《{g['title']}》，"
                          f"第{sug['chapter_number']}章改名为"
                          f"《{sug['suggested_title']}》",
                "action": ("该章已发布，系统不自动改已发布内容，"
                           "请去番茄作者后台改标题" if published else
                           "点一键改名改系统内未发布稿，发布包重新生成后"
                           "再上传"),
                "published": published})
    for pair in pairs:
        repairs.append({
            "kind": "plot_repeat",
            "chapter_number": pair["chapter_b"],
            "detail": pair["note"],
            "action": f"保留第{pair['chapter_a']}章事件线；"
                      f"第{pair['chapter_b']}章改事件推进：换冲突对象/"
                      "揭露新信息/改变结局走向，删与前章相同的骗局步骤"
                      "与段落，再重新审查",
            "published": (by_number.get(pair["chapter_b"]) or {})
            .get("status") == "PUBLISHED"})
    for g in hard_groups:
        repairs.append({
            "kind": "duplicate_event_group",
            "chapter_number": g["chapters"][-1],
            "detail": g["note"],
            "action": "保留最早一章事件线，后续章改事件推进/冲突对象/"
                      "结局走向，删同事件重演段落，再重新审查",
            "published": (by_number.get(g["chapters"][-1]) or {})
            .get("status") == "PUBLISHED"})
    readiness = platform_precheck.signing_readiness(
        all_chapters, duplicate_titles=len(groups),
        plot_repeat_pairs=len(hard_pairs), is_finished=is_finished,
        signing_mode=signing_mode)
    # 同题材已签约/在架书开篇对照：榜单样本无原文时如实标注不编造
    genre = str(project.get("genre") or "")
    samples = []
    if genre:
        samples = [e async for e in db.col("market_entries").find(
            {"genre": {"$regex": re.escape(genre)}}).limit(20)]
    readiness["opening_benchmark"] = platform_precheck.opening_benchmark(
        all_chapters, samples)
    # 签约项置顶：排在表格最后会被 max-height 滚动藏住，作者只看到硬伤全绿
    items.insert(0, {
        "key": "signing_readiness", "label": "签约就绪度（文本风险指标，非官方评分）",
        "ok": readiness["level"] == "green",
        "level": "ok" if readiness["level"] == "green" else "warning",
        "readiness_level": readiness["level"],
        "detail": f"{readiness['label']}（{readiness['score']}分）："
                  f"{readiness['advice']}"})
    errors = [i for i in items if not i["ok"] and i["level"] == "error"]
    warnings = [i for i in items if not i["ok"] and i["level"] == "warning"]
    hard_passed = not errors
    conclusion = precheck_conclusion(hard_passed, readiness,
                                     hard_issue_count=len(hard_issues))
    return {"project_id": project_id, "chapter_count": len(targets),
            "scanned_chapter_count": len(targets),
            "total_chapter_count": len(all_chapters),
            "content_chapter_count": sum(
                1 for c in all_chapters if (c.get("content") or "").strip()),
            "scanned_at": scanned_at,
            "gate_version": checks.GATE_VERSION,
            "hard_issues": hard_issues,
            "hard_issue_count": len(hard_issues),
            "character_scan": character_scan,
            "signing_readiness": readiness,
            # all_passed=硬伤过且就绪度绿灯；只过硬伤看 hard_passed
            "all_passed": conclusion["all_passed"],
            "hard_passed": hard_passed,
            "conclusion": conclusion,
            "conclusion_title": conclusion["title"],
            "conclusion_level": conclusion["level"],
            "items": items,
            "errors": errors, "warnings": warnings,
            "duplicate_title_groups": groups, "plot_repeat_pairs": pairs,
            "duplicate_event_groups": event_groups,
            "deterministic_gate_errors": gate_rows,
            "semantic_review_pending": review_rows,
            "repair_suggestions": repairs}


async def signing_checklist(db: Database, project_id: str,
                            signing_mode: str = "semi_serial",
                            is_finished: bool | None = None) -> dict:
    """签约前清单汇总：模式/字数/封面简介/重复标题/已替换进度。

    字数门槛按 2026-12 查证口径（半连载 30 万、完本按主分类
    15/30 万、连载 2/5/8 万节点），平台规则以作家后台为准。
    """
    from .detemplate import changed_chapters  # 避免循环导入
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    chapters = await _all_chapters(db, project_id)
    usable = [c for c in chapters if (c.get("content") or "").strip()]
    total_words = sum(count_cjk_words(c.get("content") or "")
                      for c in usable)
    report = await publish_precheck(
        db, project_id, is_finished=is_finished,
        signing_mode=signing_mode)
    readiness = report["signing_readiness"]
    candidates = project.get("publish_meta_candidates") or {}
    changed = await changed_chapters(db, project_id)
    # 规则隔离：门槛/标签只读该模式独立配置；未知模式不套门槛。
    rule = platform_precheck.signing_rule(signing_mode)
    if rule is None or rule.get("kind") != "long":
        raise ValueError("签约模式待确认：长篇清单只接受连载/半连载/"
                         "完本，短故事走短故事投稿包独立档位")
    threshold = rule["word_threshold"]
    mode_label = rule["label"]
    dup_groups = report.get("duplicate_title_groups") or []
    items = [
        {"key": "signing_mode", "label": "签约模式", "ok": True,
         "detail": mode_label},
        {"key": "word_count", "label": "字数门槛",
         "ok": total_words >= threshold,
         "detail": f"全书 {total_words} 字 / 门槛 {threshold} 字"
                   + ("" if total_words >= threshold
                      else f"，还差 {threshold - total_words} 字")
                   + ("（完本 15 万档分类以创建页显示为准）"
                      if signing_mode == "complete" else "")},
        {"key": "chapter_count", "label": "章节数", "ok": bool(usable),
         "detail": f"共 {len(usable)} 章有正文"},
        {"key": "readiness", "label": "文本风险指标（非官方评分）",
         "ok": readiness["level"] == "green",
         "detail": f"{readiness['score']}分 · {readiness['label']}"},
        {"key": "duplicate_titles", "label": "重复标题",
         "ok": not dup_groups,
         "detail": "无重复标题" if not dup_groups else
         f"{len(dup_groups)} 组重复，先改名再申请"},
        {"key": "meta_candidates", "label": "书名/简介候选+封面提示词",
         "ok": bool(candidates.get("title_candidates")),
         "detail": (f"书名候选 {len(candidates.get('title_candidates') or [])} 个、"
                    f"简介候选 {len(candidates.get('description_candidates') or [])} 个、"
                    "封面提示词已备" if candidates else
                    "未生成，点生成候选后再申请（封面/简介别用默认）")},
        {"key": "replaced_progress", "label": "润色章后台替换进度",
         "ok": changed["needs_replace_count"] == 0,
         "detail": (f"改动 {changed['total_changed']} 章，已替换 "
                    f"{changed['replaced_count']} 章，待替换 "
                    f"{changed['needs_replace_count']} 章；"
                    f"明显改善 {changed['grade_counts']['improved']}、"
                    f"无变化 {changed['grade_counts']['unchanged']}、"
                    f"变差 {changed['grade_counts']['worse']}")},
        {"key": "hard_checks", "label": "硬伤检查",
         "ok": report["hard_passed"],
         "detail": "硬伤全过" if report["hard_passed"] else
         f"{len(report['errors'])} 项硬伤未过，见预检清单"},
    ]
    if signing_mode == "complete":
        items.insert(2, {
            "key": "finished", "label": "完结闭环确认",
            "ok": is_finished is True,
            "detail": ("已确认完结" if is_finished is True else
                       "完本签约须写完闭环，未确认/未完结别申请")})
    blockers = [i for i in items if not i["ok"]]
    return {"project_id": project_id,
            "project_name": project.get("name") or "",
            "signing_mode": signing_mode, "mode_label": mode_label,
            "total_words": total_words, "word_threshold": threshold,
            "chapter_count": len(usable),
            "readiness": {"score": readiness["score"],
                          "level": readiness["level"],
                          "label": readiness["label"]},
            "grade_counts": changed["grade_counts"],
            "replaced_count": changed["replaced_count"],
            "total_changed": changed["total_changed"],
            "needs_replace_count": changed["needs_replace_count"],
            "meta_candidates": candidates or None,
            "items": items, "blockers": blockers,
            "ready": not blockers,
            "advice": ("清单全绿可尝试申请（平台标准不公开，不保证过审）"
                       if not blockers else
                       "先处理未过项再申请，别浪费签约机会："
                       + "、".join(i["label"] for i in blockers)),
            "reference_only": True}


def precheck_report_markdown(report: dict, project_name: str = "") -> str:
    readiness = report.get("signing_readiness") or {}
    # 旧报告无 conclusion 时按现口径重算，避免「硬伤过=预检通过」误导
    hard_issues = report.get("hard_issues") or []
    conclusion = report.get("conclusion") or precheck_conclusion(
        bool(report.get("hard_passed", report.get("all_passed"))), readiness,
        hard_issue_count=len(hard_issues))
    scanned = report.get("scanned_chapter_count",
                         report.get("chapter_count"))
    total = report.get("total_chapter_count", scanned)
    lines = [f"# 《{project_name}》存量全书扫描报告", "",
             f"- 扫描章节：{scanned}/{total} 章（全部有正文的章节，不限状态）",
             f"- 扫描时间：{report.get('scanned_at') or '未记录'}",
             f"- 规则版本：{report.get('gate_version') or '未记录'}",
             f"- 硬伤清单：{len(hard_issues)} 处",
             f"- 预检结论：{conclusion['title']}", ""]
    character_scan = report.get("character_scan") or {}
    if character_scan.get("note"):
        lines += [f"- 人物复活扫描：{character_scan['note']}", ""]
    lines += [f"## 硬伤清单（{len(hard_issues)}处）", ""]
    if not hard_issues:
        lines.append("- 已按新门禁扫描，未见英文整句、重复事件、"
                     "人物被捕复活等硬伤")
    for i in hard_issues:
        chapters = i.get("chapters") or [i.get("chapter_number")]
        where = "、".join(f"第{n}章" for n in chapters)
        lines.append(f"- {where}【{i.get('type')}】{i.get('evidence')}"
                     f"。处理：{i.get('suggestion')}")
    lines.append("")
    if readiness:
        lines += ["## 签约就绪度（文本风险指标，非官方评分）", "",
                  f"- 结论：{readiness.get('label')}（{readiness.get('score')}分）",
                  f"- 建议：{readiness.get('advice')}",
                  f"- 说明：{readiness.get('disclaimer')}", ""]
        for f in readiness.get("fixes") or []:
            lines.append(f"- [优先级{f['priority']}] {f['detail']}。处理：{f['action']}")
        lines.append("")
    lines += ["## 预检清单", ""]
    for i in report.get("items") or []:
        mark = "✅" if i["ok"] else "⚠️" if i["level"] == "warning" else "❌"
        lines.append(f"- {mark} {i['label']}：{i['detail']}")
    lines += ["", "## 修复提示", ""]
    repairs = report.get("repair_suggestions") or []
    if not repairs:
        lines.append("- 无需修复")
    for r in repairs:
        lines.append(f"- 第{r['chapter_number']}章：{r['detail']}。"
                     f"处理：{r['action']}")
    return "\n".join(lines) + "\n"


async def prepare_publish_job(db: Database, project_id: str, chapter_ids: list[str] | None = None,
                              task_id: str | None = None) -> dict:
    """为已定稿章节生成发布包并进入待发布队列。所有检查通过才生成；任何情况下不自动发布。

    同项目并发锁串行化生成，防并发 rmtree/写包互踩。
    """
    async with _package_lock(project_id):
        async with _CrossProcessPackageLock(db, project_id):
            return await _prepare_publish_job_inner(db, project_id, chapter_ids, task_id)


async def _prepare_publish_job_inner(db: Database, project_id: str,
                                     chapter_ids: list[str] | None = None,
                                     task_id: str | None = None) -> dict:
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    # 锁内清理上次写包失败/崩溃留下的临时目录（正式包不动）
    _proj_pkg = config.PACKAGE_DIR / project_id
    if _proj_pkg.is_dir() and not _proj_pkg.is_symlink():
        for _stale in list(_proj_pkg.glob(".tmp-*")) + list(_proj_pkg.glob(".old-*")):
            if _stale.is_dir() and not _stale.is_symlink():
                shutil.rmtree(_stale, ignore_errors=True)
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
    # 全书重复标题先自动改名（保留最早章），再生成发布包
    renamed = await auto_fix_duplicate_titles(
        db, project_id, only_chapter_ids={c["_id"] for c in chapters})
    if renamed:
        chapters = [c async for c in db.col("chapters").find(
            {"_id": {"$in": [c["_id"] for c in chapters]}}).sort(
                "chapter_number", 1)]
    precheck = await publish_precheck(
        db, project_id, [c["_id"] for c in chapters])
    # 情节高度重复/首句残缺等预检硬错误阻断；重复标题已自动改名不在此列
    _pre_errors = [i["detail"] for i in precheck["errors"]
                   if i["key"] != "duplicate_titles"]
    _pkg_ids = {c["_id"] for c in chapters}
    for _g in precheck["duplicate_title_groups"]:
        if any(c["chapter_id"] in _pkg_ids for c in _g["chapters"]):
            _pre_errors.append(
                f"本书中存在重复标题《{_g['title']}》："
                + "、".join(f"第{c['chapter_number']}章"
                            for c in _g["chapters"])
                + "（已发布章无法自动改名，请先处理）")
    if _pre_errors:
        raise ValueError("发布预检未通过：" + "；".join(_pre_errors))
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
    checks_result["precheck"] = precheck
    checks_result["renamed_titles"] = renamed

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
    # 唯一临时目录写入，全部成功+落包复检后原子切换；写失败旧包保留
    work_dir = config.PACKAGE_DIR / project_id / f".tmp-{job_id}-{new_id()[:8]}"
    # symlink 校验：包目录任一层为符号链接则拒绝（防写穿到包外）
    for _part in (config.PACKAGE_DIR / project_id, pkg_dir):
        if _part.is_symlink():
            raise ValueError("发布包路径包含符号链接，拒绝生成")
    (work_dir / "chapters").mkdir(parents=True, exist_ok=True)
    manifest_chapters = []
    for c in chapters:
        fname = f"chapter_{int(c['chapter_number']):04d}_{re.sub(r'[\\\\/:*?\"<>|\\s]+', '_', c.get('title') or 'untitled')[:30]}.txt"
        # 发布包 txt 用规范化段落（段间空行），粘贴到番茄后台不丢段落
        write_text_lf(work_dir / "chapters" / fname,
                      format_publish_text(c.get("title", ""), c.get("content", ""), c["chapter_number"]))
        write_text_lf(work_dir / "chapters" / f"chapter_{int(c['chapter_number']):04d}.md",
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
    # 书名/简介多版本候选 + 封面提示词进发布包（已生成候选优先合并）
    stored_candidates = project.get("publish_meta_candidates") or {}
    merged_meta = {**stored_candidates, **{
        k: v for k, v in meta.items() if v}}
    candidates = normalize_meta_candidates(
        {**merged_meta, "title": book_title, "description": book_desc},
        project)
    publish_meta = {"title": book_title, "description": book_desc, "tags": meta.get("tags", []),
                    "title_candidates": candidates["title_candidates"],
                    "description_candidates":
                        candidates["description_candidates"],
                    "cover_prompt": candidates["cover_prompt"],
                    "cover_negative_prompt":
                        candidates["cover_negative_prompt"],
                    "meta_attribution": meta_attribution,
                    "volumes": volumes_summary,
                    "genre": project.get("genre", ""), "platform": "番茄小说", "publish_mode": "manual_export",
                    "note": NO_AUTO_PUBLISH_NOTE, "chapters": manifest_chapters,
                    "checks": checks_result, "generated_at": iso(now())}
    # 模型归属只留系统内展示（job meta），不进发布包文件（Qin 定版）
    file_meta = {k: v for k, v in publish_meta.items() if k != "meta_attribution"}
    (work_dir / "meta.json").write_text(safe_json_dumps(file_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    info_md = [f"# 《{book_title}》发布包", "", f"- 题材：{project.get('genre', '')}", f"- 标签：{'、'.join(meta.get('tags', []))}",
               f"- 平台：番茄小说（人工发布）", f"- 生成时间：{iso(now())}", "", "## 简介", "", book_desc, "",
               "## 书名候选（选一个填后台）", "",
               *[f"{i}. 《{t}》" for i, t in
                 enumerate(candidates["title_candidates"], 1)], "",
               "## 简介候选（选一个填后台）", "",
               *[f"{i}. {d}" for i, d in
                 enumerate(candidates["description_candidates"], 1)], "",
               "## 封面提示词（粘贴生图工具）", "",
               candidates["cover_prompt"], "",
               f"负面提示词：{candidates['cover_negative_prompt']}", "",
               f"> {NO_AUTO_PUBLISH_NOTE}", "", "## 章节列表（按卷分组）", ""]
    write_text_lf(work_dir / "cover_prompt.txt",
                  candidates["cover_prompt"] + "\n\n负面提示词："
                  + candidates["cover_negative_prompt"] + "\n")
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
    (work_dir / "publish_info.md").write_text("\n".join(info_md), encoding="utf-8")
    manifest = {"job_id": job_id, "project_id": project_id, "project_name": project.get("name"),
                "book_title": book_title, "created_at": iso(now()), "volumes": volumes_summary,
                "chapters": manifest_chapters,
                "checks": checks_result, "mode": "manual_export"}
    (work_dir / "manifest.json").write_text(safe_json_dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 落包复检：写包期间章节可能被改/审查被推翻，切换前按最新数据复检；
    # 不通过则丢弃新包、保留旧包，绝不把过期内容切成正式包。
    try:
        fresh_chapters = [c async for c in db.col("chapters").find(
            {"_id": {"$in": [c["_id"] for c in chapters]}}).sort("chapter_number", 1)]
        _re_errors: list[str] = []
        if _package_fingerprint(fresh_chapters, project_volumes(project)) != fingerprint:
            _re_errors.append("写包期间章节内容已变化，请重新生成发布包")
        for c in fresh_chapters:
            _re_errors += await _recheck_chapter(db, c)
        if _re_errors:
            raise ValueError("发布包落包复检未通过：" + "；".join(_re_errors))
        if not (work_dir / "manifest.json").is_file():
            raise ValueError("发布包写入不完整（缺 manifest），已保留旧包")
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    # 原子切换：旧包先改名暂存，新包改名到位后删旧；切换失败尝试恢复旧包
    trash_dir = config.PACKAGE_DIR / project_id / f".old-{job_id}-{new_id()[:8]}"
    had_old = pkg_dir.exists()
    try:
        if had_old:
            pkg_dir.replace(trash_dir)
        work_dir.replace(pkg_dir)
    except BaseException:
        if had_old and trash_dir.exists() and not pkg_dir.exists():
            try:
                trash_dir.replace(pkg_dir)
            except OSError:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    if had_old:
        shutil.rmtree(trash_dir, ignore_errors=True)
    # 旧 zip 与新包不一致，删除待重新打包
    _zip = pkg_dir.with_suffix(".zip")
    if _zip.exists() and not _zip.is_symlink():
        _zip.unlink()

    job_doc = {
        "_id": job_id, "project_id": project_id, "chapter_ids": [c["_id"] for c in chapters],
        "job_type": "publish_package",
        "status": "PUBLISHED" if existing and existing.get("status") == "PUBLISHED"
                  else "PUBLISH_PENDING",
        "mode": "manual_export",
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


async def package_download_gate_errors(db: Database, job: dict) -> list[str]:
    """旧发布包下载前复检：规则上线前生成的包带硬伤不得直接下载。"""
    errors: list[str] = []
    for cid in job.get("chapter_ids") or []:
        c = await db.col("chapters").find_one({"_id": cid})
        if not c:
            continue
        for issue in checks.chapter_gate_issues(
                c.get("content") or "", c.get("title") or ""):
            if issue.get("severity") in ("major", "critical"):
                errors.append(
                    f"第{c.get('chapter_number')}章{issue['type']}："
                    f"{issue['evidence']}")
    return errors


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
