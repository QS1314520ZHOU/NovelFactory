"""故事圣经、人物档案、人物关系、剧情主线/支线、章节计划、伏笔、事件、长期记忆。"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..agents import plot_agent, world_builder_agent
from ..attribution import ensure_attribution
from ..db import Database
from ..deps import get_db, ok
from ..utils import new_id, now, page_args, paged, serialize

router = APIRouter(tags=["story"])


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


# ---------------- 故事圣经 ----------------
class BibleUpdate(BaseModel):
    world_background: str | None = None
    power_system: str | None = None
    rules: list | None = None
    locations: list | None = None
    organizations: list | None = None
    history: list | None = None
    society: str | None = None
    style_guide: str | None = None
    unresolved_conflicts: list | None = None


@router.get("/projects/{project_id}/bible")
async def get_bible(project_id: str, db: Database = Depends(get_db)):
    b = await db.col("story_bibles").find_one({"project_id": project_id})
    if b:
        item = serialize(b)
        if b.get("plan"):
            item["plan_attribution"] = serialize(await ensure_attribution(
                db, {**b, "model_attribution": b.get("plan_attribution")},
                agent="chief_editor", task_type="plan_novel"))
        if b.get("world_background") or b.get("rules"):
            item["bible_attribution"] = serialize(await ensure_attribution(
                db, {**b, "model_attribution": b.get("bible_attribution")},
                agent="world_builder", task_type="world_building"))
        if b.get("planned_characters"):
            item["characters_attribution"] = serialize(await ensure_attribution(
                db, {**b, "model_attribution": b.get("characters_attribution")},
                agent="character_designer", task_type="characters"))
        return ok(item)
    return ok(serialize(b) if b else {"project_id": project_id, "world_background": "", "rules": [], "locations": [],
                                      "organizations": [], "history": [], "unresolved_conflicts": [], "version": 0,
                                      "empty": True})


@router.put("/projects/{project_id}/bible")
async def update_bible(project_id: str, payload: BibleUpdate, db: Database = Depends(get_db)):
    if not await db.col("projects").find_one({"_id": project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    updates = _clean(payload.model_dump(exclude_unset=True))
    b = await db.col("story_bibles").find_one({"project_id": project_id})
    if not b:
        doc = {"_id": new_id("bible_"), "project_id": project_id, "world_background": "", "power_system": "", "rules": [],
               "locations": [], "organizations": [], "history": [], "style_guide": "", "unresolved_conflicts": [],
               "facts": [], "plan": {}, "version": 1, "created_at": now(), "updated_at": now(), **updates}
        await db.col("story_bibles").insert_one(doc)
    else:
        await db.col("story_bibles").update_one({"project_id": project_id}, {"$set": {
            **updates, "version": int(b.get("version", 1)) + 1, "updated_at": now()}})
    await db.log("bible", "更新故事圣经", project_id=project_id)
    return ok(serialize(await db.col("story_bibles").find_one({"project_id": project_id})), "故事圣经已保存")


@router.post("/projects/{project_id}/bible/generate")
async def generate_bible(project_id: str, db: Database = Depends(get_db)):
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    b = await db.col("story_bibles").find_one({"project_id": project_id}) or {}
    if b.get("world_background") or b.get("rules"):
        raise HTTPException(status_code=409, detail="故事圣经已存在内容，如需重新生成请先清空或直接编辑保存")
    plan = b.get("plan") or {"total_outline": project.get("total_outline", ""), "main_arc": {}}
    try:
        wb = await world_builder_agent(db, project, plan)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"世界观生成失败：{str(e)[:200]}")
    wb_attribution = wb.pop("_model_attribution", None)
    fields = {k: wb.get(k) for k in ("world_background", "power_system", "rules", "locations", "organizations",
                                      "history", "style_guide", "unresolved_conflicts")}
    await db.col("story_bibles").update_one({"project_id": project_id}, {
        "$set": {**fields, "society": wb.get("society", ""), "bible_attribution": wb_attribution,
                 "version": int(b.get("version", 0)) + 1, "updated_at": now()},
        "$setOnInsert": {"_id": new_id("bible_"), "project_id": project_id, "facts": [], "plan": {},
                         "created_at": now()}}, upsert=True)
    return ok(serialize(await db.col("story_bibles").find_one({"project_id": project_id})), "故事圣经已生成")


# ---------------- 人物 ----------------
class CharacterIn(BaseModel):
    name: str
    role: str = "配角"
    gender: str = ""
    age: str = ""
    identity: str = ""
    appearance: str = ""
    personality: str = ""
    motivation: str = ""
    speech_style: str = ""
    abilities: str = ""
    flaws: str = ""
    growth_arc: str = ""
    importance: int = 5
    current_state: dict = {}


class CharacterUpdate(BaseModel):
    name: str | None = None
    role: str | None = None
    gender: str | None = None
    age: str | None = None
    identity: str | None = None
    appearance: str | None = None
    personality: str | None = None
    motivation: str | None = None
    speech_style: str | None = None
    abilities: str | None = None
    flaws: str | None = None
    growth_arc: str | None = None
    importance: int | None = None
    current_state: dict | None = None


@router.get("/projects/{project_id}/characters")
async def list_characters(project_id: str, search: str = "", role: str = "", page: int = 1, page_size: int = 50,
                          db: Database = Depends(get_db)):
    q: dict = {"project_id": project_id}
    if search:
        q["$or"] = [{"name": {"$regex": re.escape(search), "$options": "i"}}, {"identity": {"$regex": re.escape(search), "$options": "i"}}]
    if role:
        q["role"] = role
    total = await db.col("characters").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [serialize(c) async for c in db.col("characters").find(q).sort([("importance", -1), ("created_at", 1)]).skip(skip).limit(limit)]
    return ok(paged(items, total, page, page_size))


@router.post("/projects/{project_id}/characters")
async def create_character(project_id: str, payload: CharacterIn, db: Database = Depends(get_db)):
    if not await db.col("projects").find_one({"_id": project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    if await db.col("characters").find_one({"project_id": project_id, "name": payload.name}):
        raise HTTPException(status_code=409, detail="该项目已存在同名人物")
    st = {"location": "", "condition": "正常", "goal": payload.motivation, "knowledge": [], "summary": ""}
    st.update(payload.current_state or {})
    doc = {"_id": new_id("char_"), "project_id": project_id, **payload.model_dump(exclude={"current_state"}),
           "current_state": st, "first_chapter": 1, "last_updated_chapter": 0, "version": 1,
           "created_at": now(), "updated_at": now()}
    await db.col("characters").insert_one(doc)
    await db.log("character", f"新增人物「{payload.name}」", project_id=project_id)
    return ok(serialize(doc), "人物已创建")


@router.get("/characters/{character_id}")
async def get_character(character_id: str, db: Database = Depends(get_db)):
    c = await db.col("characters").find_one({"_id": character_id})
    if not c:
        raise HTTPException(status_code=404, detail="人物不存在")
    return ok(serialize(c))


@router.put("/characters/{character_id}")
async def update_character(character_id: str, payload: CharacterUpdate, db: Database = Depends(get_db)):
    c = await db.col("characters").find_one({"_id": character_id})
    if not c:
        raise HTTPException(status_code=404, detail="人物不存在")
    updates = _clean(payload.model_dump(exclude_unset=True))
    if "name" in updates and updates["name"] != c["name"]:
        if await db.col("characters").find_one({"project_id": c["project_id"], "name": updates["name"]}):
            raise HTTPException(status_code=409, detail="该项目已存在同名人物")
    if "current_state" in updates:
        updates["current_state"] = {**(c.get("current_state") or {}), **updates["current_state"]}
    updates.update({"version": int(c.get("version", 1)) + 1, "updated_at": now()})
    res = await db.col("characters").update_one({"_id": character_id}, {"$set": updates})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="记录不存在")
    return ok(serialize(await db.col("characters").find_one({"_id": character_id})), "人物已更新")


@router.delete("/characters/{character_id}")
async def delete_character(character_id: str, db: Database = Depends(get_db)):
    res = await db.col("characters").delete_one({"_id": character_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="人物不存在")
    return ok(None, "人物已删除")


# ---------------- 人物关系 ----------------
class RelationIn(BaseModel):
    from_name: str
    to_name: str
    relation: str = ""
    description: str = ""
    since_chapter: int = 0


@router.get("/projects/{project_id}/relations")
async def list_relations(project_id: str, db: Database = Depends(get_db)):
    items = [serialize(r) async for r in db.col("character_relations").find({"project_id": project_id})]
    return ok({"items": items, "total": len(items)})


@router.post("/projects/{project_id}/relations")
async def create_relation(project_id: str, payload: RelationIn, db: Database = Depends(get_db)):
    if payload.from_name == payload.to_name:
        raise HTTPException(status_code=400, detail="人物关系不能指向自己")
    if await db.col("character_relations").find_one({"project_id": project_id, "from_name": payload.from_name, "to_name": payload.to_name}):
        raise HTTPException(status_code=409, detail="该人物关系已存在")
    doc = {"_id": new_id("rel_"), "project_id": project_id, **payload.model_dump(), "created_at": now(), "updated_at": now()}
    await db.col("character_relations").insert_one(doc)
    return ok(serialize(doc), "人物关系已创建")


class RelationUpdate(BaseModel):
    from_name: str | None = None
    to_name: str | None = None
    relation: str | None = None
    description: str | None = None
    since_chapter: int | None = None


@router.put("/relations/{relation_id}")
async def update_relation(relation_id: str, payload: RelationUpdate, db: Database = Depends(get_db)):
    r = await db.col("character_relations").find_one({"_id": relation_id})
    if not r:
        raise HTTPException(status_code=404, detail="关系不存在")
    updates = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    from_name = updates.get("from_name", r.get("from_name"))
    to_name = updates.get("to_name", r.get("to_name"))
    if from_name == to_name:
        raise HTTPException(status_code=400, detail="人物关系不能指向自己")
    dup = await db.col("character_relations").find_one({
        "project_id": r["project_id"], "from_name": from_name, "to_name": to_name, "_id": {"$ne": relation_id}})
    if dup:
        raise HTTPException(status_code=409, detail="该人物关系已存在")
    if updates:
        updates["updated_at"] = now()
        res = await db.col("character_relations").update_one({"_id": relation_id}, {"$set": updates})
        if res.matched_count == 0:
            raise HTTPException(status_code=404, detail="记录不存在")
    return ok(serialize(await db.col("character_relations").find_one({"_id": relation_id})), "人物关系已更新")


@router.delete("/relations/{relation_id}")
async def delete_relation(relation_id: str, db: Database = Depends(get_db)):
    res = await db.col("character_relations").delete_one({"_id": relation_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="关系不存在")
    return ok(None, "人物关系已删除")


# ---------------- 剧情弧 ----------------
class ArcIn(BaseModel):
    arc_type: str = "sub"
    title: str
    description: str = ""
    status: str = "active"
    priority: int = 5
    chapters: str = ""
    planned_end_chapter: int | None = None


@router.get("/projects/{project_id}/arcs")
async def list_arcs(project_id: str, db: Database = Depends(get_db)):
    items = [serialize(a) async for a in db.col("plot_arcs").find({"project_id": project_id}).sort([("priority", 1), ("created_at", 1)])]
    return ok({"items": items, "total": len(items)})


@router.post("/projects/{project_id}/arcs")
async def create_arc(project_id: str, payload: ArcIn, db: Database = Depends(get_db)):
    if not await db.col("projects").find_one({"_id": project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    doc = {"_id": new_id("arc_"), "project_id": project_id, **payload.model_dump(), "progress": 0,
           "start_chapter": 1, "created_at": now(), "updated_at": now()}
    await db.col("plot_arcs").insert_one(doc)
    return ok(serialize(doc), "剧情线已创建")


class ArcUpdate(BaseModel):
    arc_type: str | None = None
    title: str | None = None
    description: str | None = None
    status: str | None = None
    priority: int | None = None
    chapters: str | None = None
    planned_end_chapter: int | None = None
    progress: float | None = None
    stages: list | None = None


@router.put("/arcs/{arc_id}")
async def update_arc(arc_id: str, payload: ArcUpdate, db: Database = Depends(get_db)):
    a = await db.col("plot_arcs").find_one({"_id": arc_id})
    if not a:
        raise HTTPException(status_code=404, detail="剧情线不存在")
    updates = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if updates:
        updates["updated_at"] = now()
        res = await db.col("plot_arcs").update_one({"_id": arc_id}, {"$set": updates})
        if res.matched_count == 0:
            raise HTTPException(status_code=404, detail="记录不存在")
    return ok(serialize(await db.col("plot_arcs").find_one({"_id": arc_id})), "剧情线已更新")


@router.delete("/arcs/{arc_id}")
async def delete_arc(arc_id: str, db: Database = Depends(get_db)):
    res = await db.col("plot_arcs").delete_one({"_id": arc_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="剧情线不存在")
    return ok(None, "剧情线已删除")


# ---------------- 章节计划 ----------------
class PlanGenerateIn(BaseModel):
    start_chapter: int | None = Field(default=None, ge=1)
    count: int = Field(default=5, ge=1, le=20)


class PlanUpdate(BaseModel):
    title: str | None = None
    goal: str | None = None
    summary: str | None = None
    scenes: list | None = None
    key_events: list | None = None
    character_focus: list | None = None
    ending_hook: str | None = None
    status: str | None = None


@router.get("/projects/{project_id}/chapter-plans")
async def list_plans(project_id: str, page: int = 1, page_size: int = 20, status: str = "",
                     db: Database = Depends(get_db)):
    q: dict = {"project_id": project_id}
    if status:
        q["status"] = status
    total = await db.col("chapter_plans").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = []
    async for plan_doc in db.col("chapter_plans").find(q).sort("chapter_number", 1).skip(skip).limit(limit):
        item = serialize(plan_doc)
        item["model_attribution"] = serialize(await ensure_attribution(
            db, plan_doc, agent="plot_planner", task_type="plot_plan"))
        items.append(item)
    return ok(paged(items, total, page, page_size))


@router.post("/projects/{project_id}/chapter-plans/generate")
async def generate_plans(project_id: str, payload: PlanGenerateIn, db: Database = Depends(get_db)):
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    count = max(1, min(20, payload.count))
    existing = [p async for p in db.col("chapter_plans").find({"project_id": project_id}).sort("chapter_number", 1)]
    have = {p["chapter_number"] for p in existing}
    if payload.start_chapter is None:
        start = 1
        while start in have:
            start += 1
    else:
        start = payload.start_chapter
    numbers = []
    n = start
    while len(numbers) < count:
        if n not in have:
            numbers.append(n)
        n += 1
    bible = await db.col("story_bibles").find_one({"project_id": project_id}) or {}
    chars = [c async for c in db.col("characters").find({"project_id": project_id})]
    arcs = [a async for a in db.col("plot_arcs").find({"project_id": project_id})]
    plan = bible.get("plan") or {"total_outline": project.get("total_outline", "")}
    try:
        pp = await plot_agent(db, project, plan, bible, chars, arcs, existing, start_chapter=numbers[0], count=len(numbers))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"章节计划生成失败：{str(e)[:200]}")
    pp_attribution = pp.pop("_model_attribution", None) if isinstance(pp, dict) else None
    saved = 0
    for p in (pp.get("plans") or [])[:len(numbers)]:
        try:
            cn = int(p.get("chapter_number"))
        except Exception:
            continue
        if cn not in numbers:
            continue
        await db.col("chapter_plans").update_one(
            {"project_id": project_id, "chapter_number": cn},
            {"$set": {"title": p.get("title", f"第{cn}章"), "goal": p.get("goal", ""), "summary": p.get("summary", ""),
                      "scenes": p.get("scenes", []), "key_events": p.get("key_events", []),
                      "character_focus": p.get("character_focus", []), "foreshadow_actions": p.get("foreshadow_actions", []),
                      "ending_hook": p.get("ending_hook", ""),
                      "model_attribution": pp_attribution, "updated_at": now()},
             "$setOnInsert": {"_id": new_id("plan_"), "project_id": project_id, "chapter_number": cn,
                              "status": "planned", "created_at": now()}}, upsert=True)
        saved += 1
    if saved == 0:
        raise HTTPException(status_code=502, detail="剧情智能体未返回有效的章节计划")
    items = [serialize(p) async for p in db.col("chapter_plans").find({"project_id": project_id, "chapter_number": {"$in": numbers}}).sort("chapter_number", 1)]
    return ok({"plans": items, "saved": saved}, f"已生成 {saved} 章计划")


@router.put("/chapter-plans/{plan_id}")
async def update_plan(plan_id: str, payload: PlanUpdate, db: Database = Depends(get_db)):
    p = await db.col("chapter_plans").find_one({"_id": plan_id})
    if not p:
        raise HTTPException(status_code=404, detail="章节计划不存在")
    updates = _clean(payload.model_dump(exclude_unset=True))
    updates["updated_at"] = now()
    res = await db.col("chapter_plans").update_one({"_id": plan_id}, {"$set": updates})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="记录不存在")
    return ok(serialize(await db.col("chapter_plans").find_one({"_id": plan_id})), "章节计划已更新")


# ---------------- 伏笔 ----------------
class ForeshadowIn(BaseModel):
    title: str
    description: str = ""
    planted_chapter: int = 1
    planned_payoff_chapter: int | None = None
    status: str = "open"


class ForeshadowUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    planned_payoff_chapter: int | None = None
    status: str | None = None
    resolved_chapter: int | None = None


@router.get("/projects/{project_id}/foreshadows")
async def list_foreshadows(project_id: str, status: str = "", db: Database = Depends(get_db)):
    q: dict = {"project_id": project_id}
    if status:
        q["status"] = status
    items = [serialize(f) async for f in db.col("foreshadows").find(q).sort("planted_chapter", 1)]
    return ok({"items": items, "total": len(items)})


@router.post("/projects/{project_id}/foreshadows")
async def create_foreshadow(project_id: str, payload: ForeshadowIn, db: Database = Depends(get_db)):
    if not await db.col("projects").find_one({"_id": project_id}):
        raise HTTPException(status_code=404, detail="项目不存在")
    if await db.col("foreshadows").find_one(
            {"project_id": project_id, "title": payload.title}):
        raise HTTPException(status_code=409, detail="该项目已存在同名伏笔")
    doc = {"_id": new_id("fs_"), "project_id": project_id, **payload.model_dump(), "latest_update": "",
           "history": [], "resolved_chapter": None, "created_at": now(), "updated_at": now()}
    await db.col("foreshadows").insert_one(doc)
    return ok(serialize(doc), "伏笔已创建")


@router.put("/foreshadows/{foreshadow_id}")
async def update_foreshadow(foreshadow_id: str, payload: ForeshadowUpdate, db: Database = Depends(get_db)):
    f = await db.col("foreshadows").find_one({"_id": foreshadow_id})
    if not f:
        raise HTTPException(status_code=404, detail="伏笔不存在")
    updates = _clean(payload.model_dump(exclude_unset=True))
    if "title" in updates and updates["title"] != f.get("title"):
        if await db.col("foreshadows").find_one(
                {"project_id": f["project_id"], "title": updates["title"],
                 "_id": {"$ne": foreshadow_id}}):
            raise HTTPException(status_code=409, detail="该项目已存在同名伏笔")
    updates["updated_at"] = now()
    res = await db.col("foreshadows").update_one({"_id": foreshadow_id}, {"$set": updates})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="记录不存在")
    return ok(serialize(await db.col("foreshadows").find_one({"_id": foreshadow_id})), "伏笔已更新")


@router.delete("/foreshadows/{foreshadow_id}")
async def delete_foreshadow(foreshadow_id: str, db: Database = Depends(get_db)):
    res = await db.col("foreshadows").delete_one({"_id": foreshadow_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="伏笔不存在")
    return ok(None, "伏笔已删除")


# ---------------- 事件 / 记忆 ----------------
@router.get("/projects/{project_id}/events")
async def list_events(project_id: str, page: int = 1, page_size: int = 20, db: Database = Depends(get_db)):
    q = {"project_id": project_id}
    total = await db.col("story_events").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [serialize(e) async for e in db.col("story_events").find(q).sort("chapter_number", 1).skip(skip).limit(limit)]
    return ok(paged(items, total, page, page_size))


@router.get("/projects/{project_id}/memories")
async def list_memories(project_id: str, page: int = 1, page_size: int = 20, db: Database = Depends(get_db)):
    q = {"project_id": project_id}
    total = await db.col("story_memories").count_documents(q)
    skip, limit = page_args(page, page_size)
    items = [serialize(m) async for m in db.col("story_memories").find(q).sort([("chapter_number", -1), ("version", -1)]).skip(skip).limit(limit)]
    return ok(paged(items, total, page, page_size))


@router.get("/memories/{memory_id}")
async def get_memory(memory_id: str, db: Database = Depends(get_db)):
    m = await db.col("story_memories").find_one({"_id": memory_id})
    if not m:
        raise HTTPException(status_code=404, detail="记忆不存在")
    return ok(serialize(m))
