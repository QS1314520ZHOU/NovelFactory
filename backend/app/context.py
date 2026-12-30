"""故事上下文构建：任何章节生成任务都必须读取本项目的故事圣经、人物当前状态、记忆与章节计划。"""
from __future__ import annotations

from typing import Any

from .db import Database
from .utils import safe_json_dumps


async def latest_memories(db: Database, project_id: str, limit: int = 8) -> list[dict]:
    """每个章节取最新版本记忆，按章节号升序返回最近 limit 章。"""
    rows = await db.col("story_memories").aggregate([
        {"$match": {"project_id": project_id}},
        {"$sort": {"chapter_number": -1, "version": -1}},
        {"$group": {"_id": "$chapter_number", "doc": {"$first": "$$ROOT"}}},
        {"$sort": {"_id": -1}},
        {"$limit": limit},
    ]).to_list(limit)
    return [r["doc"] for r in sorted(rows, key=lambda r: r["_id"])]


async def build_chapter_context(db: Database, project_id: str, chapter_number: int) -> dict:
    project = await db.col("projects").find_one({"_id": project_id})
    bible = await db.col("story_bibles").find_one({"project_id": project_id}) or {}
    characters = [c async for c in db.col("characters").find({"project_id": project_id}).sort("importance", -1)]
    relations = [r async for r in db.col("character_relations").find({"project_id": project_id})]
    arcs = [a async for a in db.col("plot_arcs").find({"project_id": project_id})]
    plan = await db.col("chapter_plans").find_one({"project_id": project_id, "chapter_number": chapter_number})
    foreshadows = [f async for f in db.col("foreshadows").find(
        {"project_id": project_id, "status": {"$ne": "resolved"}}).sort("planted_chapter", 1)]
    memories = await latest_memories(db, project_id, limit=8)
    prev_chapters = [c async for c in db.col("chapters").find(
        {"project_id": project_id, "chapter_number": {"$lt": chapter_number}, "status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}},
        {"chapter_number": 1, "title": 1, "summary": 1, "content": 1}).sort("chapter_number", -1).limit(3)]
    prev_chapters.sort(key=lambda c: c["chapter_number"])
    prev = prev_chapters[-1] if prev_chapters else None
    prev_tail = (prev or {}).get("content", "")[-900:]
    recent_summaries = [{"chapter_number": c["chapter_number"], "title": c.get("title", ""), "summary": c.get("summary", "")}
                        for c in prev_chapters]
    recent_events = [e async for e in db.col("story_events").find(
        {"project_id": project_id, "chapter_number": {"$lt": chapter_number}}).sort("chapter_number", -1).limit(15)]
    recent_events.reverse()
    char_states = []
    for c in characters:
        st = c.get("current_state") or {}
        char_states.append({
            "name": c["name"], "role": c.get("role"), "personality": c.get("personality"),
            "speech_style": c.get("speech_style"), "motivation": c.get("motivation"),
            "location": st.get("location", ""), "condition": st.get("condition", "正常"),
            "goal": st.get("goal", ""), "state_summary": st.get("summary", ""),
            "knowledge": st.get("knowledge", []), "last_updated_chapter": c.get("last_updated_chapter"),
        })
    facts: list[str] = []
    unresolved: list[str] = []
    for m in memories:
        for f in m.get("facts") or []:
            if f not in facts:
                facts.append(f)
        for u in m.get("unresolved_conflicts") or []:
            if u not in unresolved:
                unresolved.append(u)
    return {
        "project_id": project_id,
        "project_name": (project or {}).get("name"),
        "style_guide": (project or {}).get("style_guide") or bible.get("style_guide", ""),
        "total_outline": (project or {}).get("total_outline", ""),
        "bible": {
            "world_background": bible.get("world_background", ""),
            "rules": bible.get("rules", []),
            "locations": bible.get("locations", []),
            "organizations": bible.get("organizations", []),
            "history": bible.get("history", []),
            "power_system": bible.get("power_system", ""),
            "unresolved_conflicts": bible.get("unresolved_conflicts", []),
        },
        "characters": char_states,
        "relations": [{"from": r.get("from_name"), "to": r.get("to_name"), "relation": r.get("relation"),
                       "description": r.get("description")} for r in relations],
        "arcs": [{"arc_type": a.get("arc_type"), "title": a.get("title"), "description": a.get("description"),
                  "progress": a.get("progress"), "status": a.get("status")} for a in arcs],
        "chapter_plan": _strip_plan(plan) if plan else None,
        "foreshadows": [{"title": f.get("title"), "description": f.get("description"), "status": f.get("status"),
                         "planted_chapter": f.get("planted_chapter")} for f in foreshadows],
        "memories": [{"chapter_number": m["chapter_number"], "version": m.get("version"),
                      "summary": m.get("summary"), "facts": m.get("facts", [])} for m in memories],
        "recent_summaries": recent_summaries,
        "recent_events": [{"chapter_number": e.get("chapter_number"), "event": e.get("event")} for e in recent_events],
        "facts": facts,
        "unresolved_conflicts": unresolved,
        "previous_chapter_tail": prev_tail,
        "previous_chapter_number": (prev or {}).get("chapter_number"),
        "chapter_number": chapter_number,
    }


def _strip_plan(plan: dict) -> dict:
    return {k: v for k, v in plan.items() if k not in ("_id", "created_at", "updated_at")}


def context_as_prompt(ctx: dict, max_chars: int = 9000) -> str:
    """把上下文压缩为中文提示文本。"""
    import json
    b = ctx["bible"]
    lines = []
    lines.append(f"【作品】{ctx['project_name']}（第{ctx['chapter_number']}章）")
    if ctx.get("style_guide"):
        lines.append(f"【文风要求】{ctx['style_guide']}")
    if ctx.get("total_outline"):
        lines.append(f"【总体大纲】{ctx['total_outline'][:1200]}")
    lines.append("【世界观规则】" + "；".join(
        (r.get("description") if isinstance(r, dict) else str(r)) for r in (b.get("rules") or [])[:8]))
    lines.append("【世界背景】" + (b.get("world_background") or "")[:600])
    lines.append("【人物当前状态（以此为准）】")
    for c in ctx["characters"]:
        lines.append(f"- {c['name']}（{c.get('role','')}）：位置={c.get('location','')}；状态={c.get('condition','')}；"
                     f"目标={c.get('goal','')}；性格={c.get('personality','')}；语言风格={c.get('speech_style','')}；"
                     f"最近更新=第{c.get('last_updated_chapter')}章")
        if c.get("knowledge"):
            lines.append(f"  已知信息：{'；'.join(str(k) for k in c['knowledge'][:6])}")
    if ctx["relations"]:
        lines.append("【人物关系】" + "；".join(f"{r['from']}-{r['to']}:{r['relation']}" for r in ctx["relations"]))
    if ctx["foreshadows"]:
        lines.append("【未回收伏笔】" + "；".join(f"{f['title']}（{f['status']}，第{f['planted_chapter']}章埋下）"
                                             for f in ctx["foreshadows"][:8]))
    if ctx["facts"]:
        lines.append("【已发生事实】" + "；".join(ctx["facts"][-25:]))
    if ctx["recent_summaries"]:
        lines.append("【前文章节摘要】" + "；".join(f"第{s['chapter_number']}章《{s['title']}》：{s['summary']}"
                                              for s in ctx["recent_summaries"]))
    if ctx.get("previous_chapter_tail"):
        lines.append("【上一章结尾原文】\n" + ctx["previous_chapter_tail"])
    if ctx.get("chapter_plan"):
        lines.append("【本章计划】\n" + safe_json_dumps(ctx["chapter_plan"], ensure_ascii=False)[:1800])
    text = "\n".join(lines)
    return text[:max_chars]
