"""故事上下文构建：任何章节生成任务都必须读取本项目的故事圣经、人物当前状态、记忆与章节计划。"""
from __future__ import annotations

import asyncio

from .db import Database
from .utils import safe_json_dumps


async def latest_memories(db: Database, project_id: str, limit: int = 8,
                          before_chapter: int | None = None) -> list[dict]:
    """每个章节取最新版本记忆，按章节号升序返回最近 limit 章。

    before_chapter 给定时只取该章之前的记忆：重产旧章时未来章节记忆
    不得泄漏进上下文（人物/剧情会提前知道未来）。
    """
    match: dict = {"project_id": project_id}
    if before_chapter is not None:
        match["chapter_number"] = {"$lt": int(before_chapter)}
    rows = await db.col("story_memories").aggregate([
        {"$match": match},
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
            {"project_id": project_id, "status": {"$ne": "resolved"},
             "$or": [{"planted_chapter": {"$lt": chapter_number}},
                     {"planted_chapter": None},
                     {"planted_chapter": {"$exists": False}}]}).sort("planted_chapter", 1).limit(200)),
        latest_memories(db, project_id, limit=8, before_chapter=chapter_number),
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
    prev_opening = (prev or {}).get("content", "")[:900]
    recent_summaries = [{"chapter_number": c["chapter_number"], "title": c.get("title", ""), "summary": c.get("summary", "")}
                        for c in prev_chapters]
    recent_events.reverse()
    focus_names = set()
    if plan:
        for n in plan.get("character_focus") or []:
            focus_names.add(str(n))
        for sc in plan.get("scenes") or []:
            if isinstance(sc, dict):
                for n in sc.get("characters") or []:
                    focus_names.add(str(n))
    char_states = []
    for c in characters:
        st = c.get("current_state") or {}
        knowledge = [str(k) for k in (st.get("knowledge") or [])]
        char_states.append({
            "name": c["name"], "role": c.get("role"), "personality": c.get("personality"),
            "speech_style": c.get("speech_style"), "motivation": c.get("motivation"),
            "age": st.get("age") or c.get("age", ""),
            "identity": st.get("identity") or c.get("identity", ""),
            "abilities": st.get("abilities") or c.get("abilities", ""),
            "inventory": st.get("inventory", []),
            "injury": st.get("injury", ""),
            "location": st.get("location", ""), "condition": st.get("condition", "正常"),
            "goal": st.get("goal", ""), "state_summary": st.get("summary", ""),
            # knowledge 最新优先：最近得知的信息排前面，截断时保最新
            "knowledge": list(reversed(knowledge)),
            "last_updated_chapter": c.get("last_updated_chapter"),
            "importance": c.get("importance", 5),
            "in_current_plan": c["name"] in focus_names,
        })

    def _char_priority(c: dict):
        import re as _re
        dead = bool(_re.search(r"死亡|已死|阵亡|身亡",
                               f"{c.get('condition', '')} {c.get('state_summary', '')}"))
        return (0 if c.get("in_current_plan") else 1,
                0 if dead else 1,
                0 if c.get("role") == "主角" else 1,
                -int(c.get("importance") or 5))
    char_states.sort(key=_char_priority)
    facts: list[str] = []
    unresolved: list[str] = []
    _seen_f: set[str] = set()
    _seen_u: set[str] = set()
    # bible facts 读回：长期事实常驻（带章号的只取本章之前，防未来泄漏；
    # 存量无章号事实视为既定设定读回）
    bible_facts: list[str] = []
    future_tagged: set[str] = set()
    for rec in bible.get("fact_records") or []:
        if isinstance(rec, dict) and rec.get("fact"):
            ch = rec.get("chapter")
            if isinstance(ch, int) and ch >= chapter_number:
                future_tagged.add(str(rec["fact"]))
                continue
            bible_facts.append(str(rec["fact"]))
    # 存量 bible.facts 为无章号累积事实，可能混入本章之后才发生的事实；
    # 仅排除“只出现在本章及以后记忆里”的事实，避免复审旧章时把未来状态当既定前提。
    prior_mem_facts: set[str] = set()
    future_mem_facts: set[str] = set()
    async for _fm in db.col("story_memories").find(
            {"project_id": project_id}, {"chapter_number": 1, "facts": 1}):
        _mch = _fm.get("chapter_number")
        if not isinstance(_mch, int):
            continue
        _bucket = prior_mem_facts if _mch < chapter_number else future_mem_facts
        for _f in _fm.get("facts") or []:
            _bucket.add(str(_f))
    future_only_facts = future_mem_facts - prior_mem_facts
    for f in bible.get("facts") or []:
        fs = str(f)
        if fs in future_tagged or fs in future_only_facts:
            continue
        if fs not in bible_facts:
            bible_facts.append(fs)
    for f in bible_facts:
        if f not in _seen_f:
            _seen_f.add(f)
            facts.append(f)
    for m in memories:
        for f in m.get("facts") or []:
            if f not in _seen_f:
                _seen_f.add(f)
                facts.append(f)
        for u in m.get("unresolved_conflicts") or []:
            if u not in _seen_u:
                _seen_u.add(u)
                unresolved.append(u)
    for u in bible.get("unresolved_conflicts") or []:
        if str(u) not in _seen_u:
            _seen_u.add(str(u))
            unresolved.append(str(u))
    # 关键事实选取（分层压缩）：死亡/身份/秘密/得失/突破等高权重 + 最近事实常驻，
    # 其余事实只进普通事实段按预算截尾，关键事实不被长篇历史挤掉。
    import re as _re2
    _key_pat = _re2.compile(
        r"死亡|已死|身亡|秘密|真相|身份|获得|失去|突破|晋升|结婚|订婚|仇|"
        r"背叛|失踪|被囚|重伤|昏迷|觉醒|传承|神器|钥匙|地图|约定|誓言")
    key_facts = [f for f in facts if _key_pat.search(str(f))][-20:]
    for f in facts[-8:]:
        if f not in key_facts:
            key_facts.append(f)
    # 卷摘要分层：当前卷与已完卷摘要压缩读回
    volumes = (project or {}).get("volumes") or []
    volume_summaries = []
    for v in volumes if isinstance(volumes, list) else []:
        if not isinstance(v, dict) or not v.get("summary"):
            continue
        start = v.get("start_chapter") or 0
        if isinstance(start, int) and start > chapter_number:
            continue  # 未来卷不泄漏
        volume_summaries.append({
            "number": v.get("number"), "title": v.get("title", ""),
            "start_chapter": start, "end_chapter": v.get("end_chapter"),
            "summary": str(v.get("summary"))[:300]})
    # 伏笔最新+最旧混合：最旧防遗忘回收、最新保衔接；超期（埋下 >50 章未回收
    # 或超过计划回收章）单独标记提醒
    fs_sorted = sorted(foreshadows, key=lambda f: f.get("planted_chapter") or 0)
    picked_fs: list[dict] = []
    seen_fs: set = set()
    for f in fs_sorted[:6] + list(reversed(fs_sorted[-6:])):
        if f.get("_id") not in seen_fs:
            seen_fs.add(f.get("_id"))
            picked_fs.append(f)
    foreshadow_out = []
    for f in picked_fs:
        planted = f.get("planted_chapter")
        planned = f.get("planned_payoff_chapter")
        overdue = bool(
            (isinstance(planted, int) and chapter_number - planted > 50)
            or (isinstance(planned, int) and chapter_number > planned))
        foreshadow_out.append({
            "title": f.get("title"), "description": f.get("description"),
            "status": f.get("status"), "planted_chapter": planted,
            "planned_payoff_chapter": planned, "overdue": overdue,
            "age_chapters": (chapter_number - planted
                             if isinstance(planted, int) else None)})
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
            "facts": bible_facts,
            "unresolved_conflicts": bible.get("unresolved_conflicts", []),
        },
        "characters": char_states,
        "relations": [{"from": r.get("from_name"), "to": r.get("to_name"), "relation": r.get("relation"),
                       "description": r.get("description")} for r in relations
                      if not (isinstance(r.get("since_chapter"), int)
                              and r["since_chapter"] >= chapter_number
                              and r["since_chapter"] > 0)],
        "arcs": [{"arc_type": a.get("arc_type"), "title": a.get("title"), "description": a.get("description"),
                  "progress": a.get("progress"), "status": a.get("status")} for a in arcs],
        "chapter_plan": _strip_plan(plan) if plan else None,
        "foreshadows": foreshadow_out,
        "key_facts": key_facts,
        "volume_summaries": volume_summaries,
        "memories": [{"chapter_number": m["chapter_number"], "version": m.get("version"),
                      "summary": m.get("summary"), "facts": m.get("facts", [])} for m in memories],
        "recent_summaries": recent_summaries,
        "recent_events": [{"chapter_number": e.get("chapter_number"), "event": e.get("event")} for e in recent_events],
        "facts": facts,
        "unresolved_conflicts": unresolved,
        "previous_chapter_tail": prev_tail,
        "previous_chapter_opening": prev_opening,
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
    profile="production" 用于场景/主笔/返工：分数趋势守卫激活时压缩上下文
    只留关键事实并注入守卫指令；审查/记忆走 full 不受守卫压缩影响。
    """
    b = ctx.get("bible") or {}
    plan = ctx.get("chapter_plan") or {}
    if profile == "slim":
        chars = "；".join(f"{c['name']}（{c.get('condition', '')}）" for c in ctx.get("characters", [])[:12])
        rules = "；".join(str(r.get("description") or r.get("name") or "")
                          if isinstance(r, dict) else str(r)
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
    budgets = {"head": 200, "style": 300, "outline": 500, "world": 800,
               "characters": 2000, "relations": 300, "foreshadows": 500,
               "key_facts": 700, "facts": 500, "summaries": 400,
               "events": 400, "arcs": 300, "unresolved": 300,
               "volumes": 400, "prev_tail": 700, "plan": 1600,
               "score_guard": 1900}
    guard = ctx.get("score_guard") if profile == "production" else None
    guard_level = int((guard or {}).get("level") or 0)
    if guard:
        # 守卫压缩：总预算收紧，计划与守卫指令保底，普通事实段整段去掉
        max_chars = min(max_chars, {1: 7500, 2: 6500}.get(guard_level, 5500))
    scale = max_chars / 9000 if max_chars != 9000 else 1.0
    budgets = {k: max(120, int(v * scale)) for k, v in budgets.items()}
    if guard:
        budgets.update({"plan": 1700, "score_guard": 1900, "characters": 1500,
                        "key_facts": 600, "prev_tail": 450, "world": 500,
                        "outline": 300})

    sections: dict[str, str] = {}
    sections["head"] = f"【作品】{ctx.get('project_name')}（第{ctx.get('chapter_number')}章）"
    if ctx.get("style_guide"):
        sections["style"] = "【文风要求】" + str(ctx["style_guide"])
    if ctx.get("total_outline"):
        sections["outline"] = "【总体大纲】" + str(ctx["total_outline"])
    rules = "；".join(str(r.get("description") or r.get("name") or "")
                      if isinstance(r, dict) else str(r)
                      for r in (b.get("rules") or [])[:8])
    sections["world"] = ("【世界观规则】" + rules + "\n【世界背景】"
                         + str(b.get("world_background") or "")
                         + ("\n【力量体系】" + str(b.get("power_system"))
                            if b.get("power_system") else ""))
    # 人物段：本章相关/死者/主角在前且完整，其余紧凑一行；
    # 预算截断从尾部砍紧凑行，死者状态与本章人物不被截掉
    import re as _re3
    char_lines = ["【人物当前状态（以此为准）】"]
    for c in ctx.get("characters", []):
        dead = bool(_re3.search(r"死亡|已死|阵亡|身亡",
                                f"{c.get('condition', '')} {c.get('state_summary', '')}"))
        full = c.get("in_current_plan") or dead or c.get("role") == "主角"
        if guard_level >= 2 and not full:
            continue  # 守卫升级压缩：非本章人物不进生产提示
        if full:
            extra = []
            if c.get("age"):
                extra.append(f"年龄={c['age']}")
            if c.get("identity"):
                extra.append(f"身份={c['identity']}")
            if c.get("abilities"):
                extra.append(f"能力={c['abilities']}")
            if c.get("inventory"):
                inv = c["inventory"]
                extra.append("物品=" + ("；".join(str(x) for x in inv[:6])
                                        if isinstance(inv, list) else str(inv)))
            if c.get("injury"):
                extra.append(f"伤势={c['injury']}")
            char_lines.append(
                f"- {c['name']}（{c.get('role', '')}）：位置={c.get('location', '')}；状态={c.get('condition', '')}；"
                f"目标={c.get('goal', '')}；性格={c.get('personality', '')}；语言风格={c.get('speech_style', '')}；"
                + ("；".join(extra) + "；" if extra else "")
                + f"最近更新=第{c.get('last_updated_chapter')}章")
            if c.get("knowledge"):
                # knowledge 已最新优先
                char_lines.append(f"  已知信息（最新在前）：{'；'.join(str(k) for k in c['knowledge'][:6])}")
        else:
            char_lines.append(
                f"- {c['name']}（{c.get('role', '')}）：状态={c.get('condition', '')}；"
                f"位置={c.get('location', '')}；身份={c.get('identity', '')}")
    sections["characters"] = "\n".join(char_lines)
    if ctx.get("relations") and guard_level < 2:
        sections["relations"] = "【人物关系】" + "；".join(
            f"{r['from']}-{r['to']}:{r['relation']}" for r in ctx["relations"])
    if ctx.get("foreshadows"):
        _fs = ctx["foreshadows"]
        if guard:
            _due = [f for f in _fs if f.get("overdue")
                    or (isinstance(f.get("age_chapters"), int) and f["age_chapters"] >= 20)]
            _fs = (_due or _fs)[:6]
        sections["foreshadows"] = "【未回收伏笔（最旧+最新）】" + "；".join(
            f"{f['title']}（{f['status']}，第{f['planted_chapter']}章埋下"
            + (f"，已超期 {f.get('age_chapters')} 章未回收，请尽快回收或推进"
               if f.get("overdue") else "") + "）"
            for f in _fs[:12])
    if ctx.get("key_facts"):
        _kf = ctx["key_facts"][-8:] if guard_level >= 2 else \
            ctx["key_facts"][-12:] if guard else ctx["key_facts"][-20:]
        sections["key_facts"] = "【关键事实（常驻）】" + "；".join(
            str(f) for f in _kf)
    if ctx.get("facts") and not guard:
        sections["facts"] = "【已发生事实】" + "；".join(
            str(f) for f in ctx["facts"][-25:])
    if ctx.get("unresolved_conflicts"):
        sections["unresolved"] = "【未解决冲突】" + "；".join(
            str(u) for u in ctx["unresolved_conflicts"][-10:])
    if ctx.get("arcs") and guard_level < 2:
        sections["arcs"] = "【剧情弧】" + "；".join(
            f"{a.get('title')}（{a.get('arc_type')}，进度{a.get('progress')}，{a.get('status')}）：{a.get('description') or ''}"
            for a in ctx["arcs"][:6])
    if ctx.get("recent_events") and not guard:
        sections["events"] = "【近期事件】" + "；".join(
            f"第{e.get('chapter_number')}章：{e.get('event')}"
            for e in ctx["recent_events"][-10:])
    if ctx.get("volume_summaries") and guard_level < 2:
        sections["volumes"] = "【卷摘要】" + "；".join(
            f"第{v.get('number')}卷《{v.get('title')}》：{v.get('summary')}"
            for v in ctx["volume_summaries"][-4:])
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
        if plan.get("score_guard_notes"):
            plan_lines.append("守卫要求：见上方分数趋势守卫策略，本章计划按此强化冲突与钩子。")
        sections["plan"] = "【本章计划】\n" + "\n".join(plan_lines)
    if guard and guard.get("directive"):
        sections["score_guard"] = str(guard["directive"])

    order = ["head", "style", "outline", "world", "characters", "relations",
             "arcs", "foreshadows", "key_facts", "unresolved", "volumes",
             "facts", "events", "summaries", "prev_tail", "score_guard", "plan"]
    clipped = {}
    for k in order:
        if not sections.get(k):
            continue
        if k in ("facts", "prev_tail", "summaries", "events"):
            head, _, body = sections[k].partition("】")
            clipped[k] = head + "】" + _clip_tail(body, budgets[k] - len(head) - 1)
        else:
            clipped[k] = _clip(sections[k], budgets[k])
    text = "\n".join(clipped[k] for k in order if k in clipped)
    if len(text) > max_chars:
        keep = [k for k in ("score_guard", "plan") if clipped.get(k)]
        keep_text = "\n".join(clipped[k] for k in keep)
        head_text = "\n".join(clipped[k] for k in order if k not in keep and k in clipped)
        text = _clip(head_text, max(0, max_chars - len(keep_text) - 1))
        if keep_text:
            text = text + "\n" + keep_text
    return text
