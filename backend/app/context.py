"""故事上下文构建：任何章节生成任务都必须读取本项目的故事圣经、人物当前状态、记忆与章节计划。"""
from __future__ import annotations

import asyncio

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
    async def _list(cursor):
        return [d async for d in cursor]

    (project, bible_doc, characters, relations, arcs, plan, foreshadows,
     memories, prev_chapters, recent_events) = await asyncio.gather(
        db.col("projects").find_one({"_id": project_id}),
        db.col("story_bibles").find_one({"project_id": project_id}),
        _list(db.col("characters").find({"project_id": project_id}).sort("importance", -1)),
        _list(db.col("character_relations").find({"project_id": project_id})),
        _list(db.col("plot_arcs").find({"project_id": project_id})),
        db.col("chapter_plans").find_one({"project_id": project_id, "chapter_number": chapter_number}),
        _list(db.col("foreshadows").find(
            {"project_id": project_id, "status": {"$ne": "resolved"}}).sort("planted_chapter", 1).limit(50)),
        latest_memories(db, project_id, limit=8),
        _list(db.col("chapters").find(
            {"project_id": project_id, "chapter_number": {"$lt": chapter_number},
             "status": {"$in": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]}},
            {"chapter_number": 1, "title": 1, "summary": 1, "content": 1}).sort("chapter_number", -1).limit(3)),
        _list(db.col("story_events").find(
            {"project_id": project_id, "chapter_number": {"$lt": chapter_number}}).sort("chapter_number", -1).limit(15)),
    )
    bible = bible_doc or {}
    prev_chapters.sort(key=lambda c: c["chapter_number"])
    prev = prev_chapters[-1] if prev_chapters else None
    prev_tail = (prev or {}).get("content", "")[-900:]
    recent_summaries = [{"chapter_number": c["chapter_number"], "title": c.get("title", ""), "summary": c.get("summary", "")}
                        for c in prev_chapters]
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
    _seen_f: set[str] = set()
    _seen_u: set[str] = set()
    for m in memories:
        for f in m.get("facts") or []:
            if f not in _seen_f:
                _seen_f.add(f)
                facts.append(f)
        for u in m.get("unresolved_conflicts") or []:
            if u not in _seen_u:
                _seen_u.add(u)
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


def _clip(text: str, budget: int) -> str:
    return text if len(text) <= budget else text[:max(0, budget)]


def _clip_tail(text: str, budget: int) -> str:
    """保尾截断：最新信息在尾部（事实/上一章结尾）。"""
    return text if len(text) <= budget else text[-max(0, budget):]


def context_as_prompt(ctx: dict, max_chars: int = 9000, profile: str = "full") -> str:
    """把上下文压缩为中文提示文本，按段分配字符预算。

    本章计划与人物当前状态是保底段：先按各自预算截断、最后拼装，
    人物/事实再多也不会把计划挤掉（旧实现整体截尾，计划排最后先被截）。
    profile="slim" 用于合规/原创审查：只带作品、规则要点、人物状态摘要与计划要点。
    """
    b = ctx.get("bible") or {}
    plan = ctx.get("chapter_plan") or {}
    if profile == "slim":
        chars = "；".join(f"{c['name']}（{c.get('condition', '')}）" for c in ctx.get("characters", [])[:12])
        rules = "；".join((r.get("description") if isinstance(r, dict) else str(r))
                          for r in (b.get("rules") or [])[:4])
        lines = [f"【作品】{ctx.get('project_name')}（第{ctx.get('chapter_number')}章）"]
        if rules:
            lines.append("【世界观规则要点】" + _clip(rules, 500))
        if chars:
            lines.append("【人物当前状态摘要】" + _clip(chars, 600))
        if plan:
            lines.append("【本章计划要点】" + _clip(
                f"{plan.get('title', '')}；目标：{plan.get('goal', '')}；概要：{plan.get('summary', '')}", 600))
        return _clip("\n".join(lines), max_chars)

    # 各段预算（总和约 max_chars；计划/人物保底）
    # 总和 = 9000 = max_chars 默认值，全段写满也不超限
    budgets = {"head": 200, "style": 300, "outline": 700, "world": 700,
               "characters": 2000, "relations": 400, "foreshadows": 400,
               "facts": 800, "summaries": 600, "prev_tail": 900, "plan": 2000}
    scale = max_chars / 9000 if max_chars != 9000 else 1.0
    budgets = {k: max(120, int(v * scale)) for k, v in budgets.items()}

    sections: dict[str, str] = {}
    sections["head"] = f"【作品】{ctx.get('project_name')}（第{ctx.get('chapter_number')}章）"
    if ctx.get("style_guide"):
        sections["style"] = "【文风要求】" + str(ctx["style_guide"])
    if ctx.get("total_outline"):
        sections["outline"] = "【总体大纲】" + str(ctx["total_outline"])
    rules = "；".join((r.get("description") if isinstance(r, dict) else str(r))
                      for r in (b.get("rules") or [])[:8])
    sections["world"] = ("【世界观规则】" + rules + "\n【世界背景】"
                         + str(b.get("world_background") or ""))
    char_lines = ["【人物当前状态（以此为准）】"]
    for c in ctx.get("characters", []):
        char_lines.append(
            f"- {c['name']}（{c.get('role', '')}）：位置={c.get('location', '')}；状态={c.get('condition', '')}；"
            f"目标={c.get('goal', '')}；性格={c.get('personality', '')}；语言风格={c.get('speech_style', '')}；"
            f"最近更新=第{c.get('last_updated_chapter')}章")
        if c.get("knowledge"):
            char_lines.append(f"  已知信息：{'；'.join(str(k) for k in c['knowledge'][:6])}")
    sections["characters"] = "\n".join(char_lines)
    if ctx.get("relations"):
        sections["relations"] = "【人物关系】" + "；".join(
            f"{r['from']}-{r['to']}:{r['relation']}" for r in ctx["relations"])
    if ctx.get("foreshadows"):
        sections["foreshadows"] = "【未回收伏笔】" + "；".join(
            f"{f['title']}（{f['status']}，第{f['planted_chapter']}章埋下）"
            for f in ctx["foreshadows"][:8])
    if ctx.get("facts"):
        sections["facts"] = "【已发生事实】" + "；".join(ctx["facts"][-25:])
    if ctx.get("recent_summaries"):
        sections["summaries"] = "【前文章节摘要】" + "；".join(
            f"第{s['chapter_number']}章《{s['title']}》：{s['summary']}" for s in ctx["recent_summaries"])
    if ctx.get("previous_chapter_tail"):
        sections["prev_tail"] = "【上一章结尾原文】\n" + str(ctx["previous_chapter_tail"])
    if plan:
        # 按字段抽取而非整 JSON 截断，避免关键字段被中段砍掉/非法 JSON
        plan_lines = [f"标题：{plan.get('title', '')}", f"目标：{plan.get('goal', '')}",
                      f"概要：{plan.get('summary', '')}"]
        for sc in (plan.get("scenes") or [])[:8]:
            plan_lines.append("场景：" + (sc if isinstance(sc, str)
                              else safe_json_dumps(sc, ensure_ascii=False)[:300]))
        if plan.get("key_events"):
            plan_lines.append("关键事件：" + "；".join(str(e) for e in plan["key_events"][:8]))
        if plan.get("ending_hook"):
            plan_lines.append(f"结尾钩子：{plan['ending_hook']}")
        sections["plan"] = "【本章计划】\n" + "\n".join(plan_lines)

    order = ["head", "style", "outline", "world", "characters", "relations",
             "foreshadows", "facts", "summaries", "prev_tail", "plan"]
    clipped = {}
    for k in order:
        if not sections.get(k):
            continue
        if k in ("facts", "prev_tail", "summaries"):
            head, _, body = sections[k].partition("】")
            clipped[k] = head + "】" + _clip_tail(body, budgets[k] - len(head) - 1)
        else:
            clipped[k] = _clip(sections[k], budgets[k])
    text = "\n".join(clipped[k] for k in order if k in clipped)
    if len(text) > max_chars:
        plan_text = clipped.get("plan", "")
        head_text = "\n".join(clipped[k] for k in order if k != "plan" and k in clipped)
        text = _clip(head_text, max(0, max_chars - len(plan_text) - 1))
        if plan_text:
            text = text + "\n" + plan_text
    return text
