"""专业 Agent 实现：每个 Agent 都有独立提示词、结构化输出与落库逻辑。"""
from __future__ import annotations

import json
import math
import re
from typing import Any

from pymongo.errors import DuplicateKeyError

from .checks import (ReviewValidationError, merge_issues, normalize_bool,
                     normalize_issues, normalize_risk,
                     short_story_originality, strict_risk,
                     validate_review_issues, verify_evidence)
from .context import context_as_prompt
from .db import Database
from .attribution import attribution_from_result, merge_attributions
from .llm import (BudgetExceeded, CallLimitExceeded, LLMJsonError,
                  call_json, call_llm)
from .utils import count_cjk_words, new_id, now, parse_json_loose, safe_json_dumps
from .volumes import default_volumes, sync_volumes_from_plan

COMMON_RULES = (
    "你是中文网络小说生产系统 Novel Factory 的专业 Agent。必须只输出合法 JSON（不要 Markdown 代码围栏、不要额外解释）。"
    "所有内容必须原创，禁止照搬任何已有作品的人物、情节、世界观和表达。"
)

# 章节标题口语化（Qin 定版）：存量标题财务术语堆砌
# （审计清单/盈亏平衡点/加急差旅单）像报表不像小说，后续章节改口语。
CHAPTER_TITLE_RULES = (
    "章节标题口语化：标题要像人说话、带具体事件或悬念，6-16字为宜，"
    "如「掌门把账本拍我脸上了」「这笔钱谁花的谁认」；"
    "禁止财务/公文术语堆砌（审计、清算、盈亏平衡、差旅单、坏账置换、"
    "坐标、清单、报表、KPI 等词不得作标题主体，题材梗偶尔点缀最多一个）；"
    "禁止「XX的XX」式名词短语连排、禁止每章同一种标题句式，"
    "相邻章标题句式要换（疑问/对白/结果/反常细节交替）。"
)


def S(task: str, role: str, schema: str, extra: str = "") -> str:
    return f"【任务:{task}】{COMMON_RULES}\n你的角色：{role}。\n{extra}\n输出 JSON 结构：\n{schema}"


def _attach(parsed, res, agent, task_type, stage=None):
    """把实际模型归属挂到解析结果（_model_attribution，落内容前由调用方弹出
    存元数据字段，绝不进正文/大纲内容本身）。"""
    if isinstance(parsed, dict):
        parsed["_model_attribution"] = attribution_from_result(
            res, agent=agent, task_type=task_type, stage=stage)
    return parsed


async def log_agent_run(db: Database, *, project_id: str | None, task_id: str | None, agent: str,
                        status: str, input_summary: str, output: Any = None, llm: dict | None = None,
                        error: str | None = None, extra: dict | None = None) -> str:
    rid = new_id("run_")
    doc = {
        "_id": rid, "project_id": project_id, "task_id": task_id, "agent": agent, "status": status,
        "input_summary": input_summary[:500], "output": output, "error": error,
        "model_config_id": (llm or {}).get("model_config_id"), "model_name": (llm or {}).get("model_name"),
        "call_id": (llm or {}).get("call_id"), "prompt_tokens": ((llm or {}).get("usage") or {}).get("prompt_tokens", 0),
        "completion_tokens": ((llm or {}).get("usage") or {}).get("completion_tokens", 0),
        "cost": (llm or {}).get("cost", 0.0), "fallback_from": (llm or {}).get("fallback_from"),
        "latency_ms": (llm or {}).get("latency_ms"), "created_at": now(),
        "model_attribution": attribution_from_result(
            llm or {}, agent=agent,
            stage=(extra or {}).get("stage")) if llm else None,
    }
    if extra:
        doc.update(extra)
    await db.col("agent_runs").insert_one(doc)
    return rid


# ============ 市场研究 ============
async def market_report_agent(db: Database, *, entries: list[dict], task_id: str | None = None,
                              project_id: str | None = None,
                              focus_keywords: list[str] | None = None) -> dict:
    system = S("market_report", "市场研究 Agent，负责分析合法采集的番茄小说公开市场数据",
        '{"title":str,"period":str,"summary":str,'
        '"hot_genres":[{"genre":str,"heat":0-100,"trend":"上升|平稳|下降","evidence":str}],'
        '"reader_preferences":[{"preference":str,"evidence":str}],'
        '"competition_analysis":{"overview":str,"saturated_genres":[str],"opportunities":[str]},'
        '"homogenization_risks":[str],'
        '"topic_suggestions":[{"genre":str,"direction":str,"reason":str}],'
        '"confidence":0-1}',
        "只能依据输入数据下结论，数据不足时明确说明置信度低，不得编造数据。")
    focus = "、".join(focus_keywords or []) or "无"
    user = (f"关注题材关键词：{focus}。请优先分析命中关注题材的榜单证据，但不得忽略反证或编造数据。\n"
            "以下为市场数据条目（JSON）：\n" + safe_json_dumps(entries[:80], ensure_ascii=False)[:9000])
    res = await call_json(db, task_type="market_report", agent="market_researcher", system=system,
                          user=user, project_id=project_id, task_id=task_id, temperature=0.4, max_tokens=3000)
    await log_agent_run(db, project_id=project_id, task_id=task_id, agent="market_researcher", status="success",
                        input_summary=f"基于{len(entries)}条市场数据生成报告", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "market_researcher", "market_report")


# ============ 选题 ============
TOPIC_SCHEMA = ('{"candidates":[{"title":str,"genre":str,"premise":str,"core_conflict":str,"protagonist":str,'
                '"hook":str,"originality_notes":str,"target_audience":str,'
                '"scores":{"market_heat":0-100,"competition":0-100,"expandability":0-100,'
                '"opening_appeal":0-100,"originality":0-100,"compliance_safety":0-100},'
                '"rationale":str}]}')

TOPIC_WEIGHTS = {"market_heat": 0.20, "competition": 0.15, "expandability": 0.20,
                 "opening_appeal": 0.20, "originality": 0.15, "compliance_safety": 0.10}


def score_topic(scores: dict) -> float:
    total = 0.0
    for k, w in TOPIC_WEIGHTS.items():
        try:
            v = float(scores.get(k, 0))
            if isinstance(scores.get(k), bool) or not math.isfinite(v):
                v = 0.0
        except Exception:
            v = 0.0
        total += max(0.0, min(100.0, v)) * w
    return round(total, 1)


async def topic_agent(db: Database, *, project_id: str | None, market_report: dict | None,
                      task_id: str | None, round_no: int = 1, avoid_titles: list[str] | None = None,
                      source: str = "人工选题", market_report_id: str | None = None,
                      evidence: dict | None = None,
                      candidate_status: str | None = None) -> dict:
    system = S("topic_candidates", "选题 Agent，根据市场报告提出原创长篇小说方向并量化评分",
        TOPIC_SCHEMA,
        "要求：每轮必须给出恰好 10 个候选方向；评分维度中 competition 越高表示竞争越小、越有蓝海空间；"
        "compliance_safety 越高表示越安全。避免与已有热门作品雷同，禁止复制具体人物、情节、世界观和表达。")
    mr_text = safe_json_dumps(market_report or {}, ensure_ascii=False)[:5000] if market_report else "暂无市场报告，请基于公开常识给出差异化原创方向，并降低市场热度评分的确定性。"
    avoid = "；".join((avoid_titles or [])[:20])
    user = f"市场研究报告：\n{mr_text}\n\n历史已提出过的方向（请避免重复）：{avoid or '无'}\n请给出第 {round_no} 轮的 10 个候选题材方向。"
    res = await call_json(db, task_type="topic_selection", agent="topic_selector", system=system, user=user,
                          project_id=project_id, task_id=task_id, temperature=0.9, max_tokens=5000)
    parsed = res["parsed"]
    cands = parsed.get("candidates") if isinstance(parsed, dict) else parsed
    if not isinstance(cands, list):
        raise LLMJsonError("选题 Agent 未返回 candidates 列表")
    batch_id = new_id("batch_")
    scored = []
    for c in cands[:10]:
        scores = c.get("scores") or {}
        item = {
            "_id": new_id("topic_"), "batch_id": batch_id, "project_id": project_id, "round": round_no,
            "title": str(c.get("title", "未命名方向"))[:60], "genre": c.get("genre", ""),
            "premise": c.get("premise", ""), "core_conflict": c.get("core_conflict", ""),
            "protagonist": c.get("protagonist", ""), "hook": c.get("hook", ""),
            "originality_notes": c.get("originality_notes", ""), "target_audience": c.get("target_audience", ""),
            "scores": {k: (lambda v: max(0.0, min(100.0, v)) if math.isfinite(v) else 0.0)(
                float(scores.get(k, 0) or 0) if not isinstance(scores.get(k), bool) else 0.0)
                for k in TOPIC_WEIGHTS},
            "total_score": score_topic(scores), "rationale": c.get("rationale", ""),
            "source": source, "market_report_id": market_report_id,
            "evidence": evidence or {},
            "status": "candidate", "created_at": now(), "updated_at": now(),
            "model_attribution": attribution_from_result(
                res, agent="topic_selector", task_type="topic_selection"),
        }
        scored.append(item)
    # 真实数据闭环：选题分叠加题材真实权重（有界 0.8-1.25，原始分保留）
    from .feedback import apply_genre_weight, current_genre_weights
    _weights = await current_genre_weights(db)
    for _item in scored:
        apply_genre_weight(_item, _weights)
    scored.sort(key=lambda x: x["total_score"], reverse=True)
    for rank, item in enumerate(scored, start=1):
        item["ranking"] = rank
        item["status"] = candidate_status or ("shortlisted" if rank <= 3 else "rejected")
    if not scored:
        raise LLMJsonError("选题 Agent 返回了空的候选列表")
    await db.col("topic_candidates").insert_many(scored)
    await log_agent_run(db, project_id=project_id, task_id=task_id, agent="topic_selector", status="success",
                        input_summary=f"第{round_no}轮生成{len(scored)}个候选题材", output={"batch_id": batch_id,
                        "top3": [s["title"] for s in scored[:3]]}, llm=res)
    shortlisted = scored[:3] if not candidate_status else []
    return {"batch_id": batch_id, "candidates": scored, "shortlisted": shortlisted}


async def adopt_topic(db: Database, candidate_id: str, project_id: str | None = None) -> dict:
    """采用选题：原子认领防并发孤儿/覆盖。

    - 已 adopted 到同一项目：幂等返回，不覆盖项目字段/状态（防 writing 被打回 planning）；
    - 已 adopted 到其他项目：拒绝；
    - 认领时先把目标 project_id 写到候选（CAS），再建项目：中途崩溃重试
      复用同一 project_id，不产生孤儿项目；项目不存在则按认领 id 补建。
    """
    cand = await db.col("topic_candidates").find_one({"_id": candidate_id})
    if not cand:
        raise ValueError("候选题材不存在")
    if cand.get("status") == "adopted" and cand.get("project_id"):
        if project_id and project_id != cand["project_id"]:
            raise ValueError("该选题已被其他项目采用")
        proj = await db.col("projects").find_one({"_id": cand["project_id"]})
        if proj:
            return proj
        project_id = cand["project_id"]  # 项目丢失：按原 id 补建，不新建孤儿
    target_id = project_id or cand.get("project_id") or new_id("proj_")
    claim = new_id("adopt_")
    claimed = await db.col("topic_candidates").find_one_and_update(
        {"_id": candidate_id, "status": {"$ne": "adopted"},
         "$or": [{"project_id": None}, {"project_id": {"$exists": False}},
                 {"project_id": target_id}]},
        {"$set": {"project_id": target_id, "adopt_claim": claim,
                  "updated_at": now()}})
    if claimed is None:
        # 并发胜者已认领/采用：回查其结果
        fresh = await db.col("topic_candidates").find_one({"_id": candidate_id})
        if fresh and fresh.get("project_id"):
            if project_id and project_id != fresh["project_id"]:
                raise ValueError("该选题已被其他项目采用")
            proj = await db.col("projects").find_one({"_id": fresh["project_id"]})
            if proj:
                return proj
            target_id = fresh["project_id"]
            claim = fresh.get("adopt_claim") or claim
        else:
            raise ValueError("选题采用冲突，请重试")
    proj = await db.col("projects").find_one({"_id": target_id})
    created = False
    if not proj:
        try:
            await db.col("projects").insert_one({
                "_id": target_id, "name": f"未命名作品-{new_id()[:6]}",
                "genre": cand.get("genre", ""),
                "description": cand.get("premise", ""),
                "target_audience": cand.get("target_audience", ""),
                "status": "planning", "total_outline": "", "style_guide": "",
                "target_chapters": 200, "cost_limit": 0.0, "model_overrides": {},
                "volumes": default_volumes(), "volumes_manual": False,
                "auto_continue": False, "auto_continue_max_chapters": 10,
                "auto_continue_count": 0, "auto_continue_stop_reason": None,
                "adopted_candidate_id": candidate_id,
                "created_at": now(), "updated_at": now()})
            created = True
        except DuplicateKeyError:
            proj = await db.col("projects").find_one({"_id": target_id})
            if not proj:
                raise
        proj = await db.col("projects").find_one({"_id": target_id})
    if project_id and not created and proj.get("adopted_candidate_id") \
            and proj["adopted_candidate_id"] != candidate_id:
        raise ValueError("该项目已采用其他选题")
    name = (cand.get("title") or proj.get("name") or "未命名作品")[:40]
    # 只在新建/未采用选题时写选题字段；状态只允许 draft/planning -> planning，
    # 不把已进入 writing 等状态的项目打回、不覆盖人工改名（同名冲突保留原名）
    if created or not proj.get("topic"):
        updates = {"genre": cand.get("genre", ""),
                   "description": cand.get("premise", ""),
                   "target_audience": cand.get("target_audience", ""),
                   "adopted_candidate_id": candidate_id,
                   "topic": {"candidate_id": candidate_id, "title": name,
                             "core_conflict": cand.get("core_conflict", ""),
                             "hook": cand.get("hook", ""),
                             "protagonist": cand.get("protagonist", ""),
                             "originality_notes": cand.get("originality_notes", "")},
                   "updated_at": now()}
        if proj.get("status") in (None, "draft", "planning"):
            updates["status"] = "planning"
        try:
            await db.col("projects").update_one(
                {"_id": target_id}, {"$set": {**updates, "name": name}})
        except DuplicateKeyError:
            await db.col("projects").update_one(
                {"_id": target_id}, {"$set": updates})
    res = await db.col("topic_candidates").update_one(
        {"_id": candidate_id, "project_id": target_id},
        {"$set": {"status": "adopted", "updated_at": now()},
         "$unset": {"adopt_claim": ""}})
    if res.matched_count == 0:
        fresh = await db.col("topic_candidates").find_one({"_id": candidate_id})
        if not fresh or fresh.get("project_id") != target_id:
            raise ValueError("选题采用冲突，请重试")
    await db.col("topic_candidates").update_many(
        {"batch_id": cand.get("batch_id"), "_id": {"$ne": candidate_id},
         "status": "shortlisted"},
        {"$set": {"status": "rejected", "updated_at": now()}})
    await db.log("topic", f"采用候选题材《{name}》", project_id=target_id,
                 candidate_id=candidate_id)
    return await db.col("projects").find_one({"_id": target_id})


# ============ 总编 / 世界观 / 人物 / 剧情 ============
async def chief_editor_agent(db: Database, project: dict, task_id: str | None = None) -> dict:
    system = S("novel_plan", "总编 Agent，负责整本小说的核心定位、核心冲突、开篇卖点、节奏与总体大纲",
        '{"core_positioning":str,"core_conflict":str,"story_direction":str,"opening_hook":str,'
        '"pacing_strategy":str,"style_guide":str,"total_outline":str,"target_chapters":int,'
        '"main_arc":{"title":str,"description":str,"stages":[{"name":str,"chapters":str,"summary":str}]},'
        '"sub_arcs":[{"title":str,"description":str,"chapters":str}],'
        '"volume_plan":[{"volume":int,"title":str,"chapters":str,"summary":str}]}',
        "大纲要能支撑长篇小说连载，阶段清晰、冲突递进、开篇三章必须有强钩子。")
    user = (f"作品名：{project.get('name')}\n题材：{project.get('genre')}\n简介：{project.get('description')}\n"
            f"目标读者：{project.get('target_audience')}\n选题信息：{safe_json_dumps(project.get('topic') or {}, ensure_ascii=False)}")
    res = await call_json(db, task_type="plan_novel", agent="chief_editor", system=system, user=user,
                          project_id=project["_id"], task_id=task_id, temperature=0.8, max_tokens=4000)
    await log_agent_run(db, project_id=project["_id"], task_id=task_id, agent="chief_editor", status="success",
                        input_summary=f"为《{project.get('name')}》设计总体方案", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "chief_editor", "plan_novel")


async def world_builder_agent(db: Database, project: dict, plan: dict, task_id: str | None = None) -> dict:
    system = S("world_bible", "世界观 Agent，负责世界背景、规则体系、地点、组织、历史与未解决冲突",
        '{"world_background":str,"power_system":str,'
        '"rules":[{"name":str,"description":str,"limits":str}],'
        '"locations":[{"name":str,"description":str,"significance":str}],'
        '"organizations":[{"name":str,"description":str,"stance":str}],'
        '"history":[{"time":str,"event":str,"impact":str}],'
        '"society":str,"style_guide":str,"unresolved_conflicts":[str]}',
        "规则必须有明确限制，避免万能设定；世界观需服务于核心冲突。")
    user = (f"作品：{project.get('name')}，题材：{project.get('genre')}\n简介：{project.get('description')}\n"
            f"总编方案：{safe_json_dumps(plan, ensure_ascii=False)[:5000]}")
    res = await call_json(db, task_type="world_building", agent="world_builder", system=system, user=user,
                          project_id=project["_id"], task_id=task_id, temperature=0.8, max_tokens=3500)
    await log_agent_run(db, project_id=project["_id"], task_id=task_id, agent="world_builder", status="success",
                        input_summary="构建世界观与规则体系", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "world_builder", "world_building")


async def character_agent(db: Database, project: dict, plan: dict, bible: dict, task_id: str | None = None) -> dict:
    system = S("characters", "人物 Agent，负责创建人物档案、性格、动机、语言风格、成长线与人物关系",
        '{"characters":[{"name":str,"role":"主角|配角|反派|导师|其他","gender":str,"age":str,"identity":str,'
        '"appearance":str,"personality":str,"motivation":str,"speech_style":str,"abilities":str,"flaws":str,'
        '"growth_arc":str,"importance":1-10,"initial_state":{"location":str,"condition":str,"goal":str}}],'
        '"relations":[{"from":str,"to":str,"relation":str,"description":str}]}',
        "人物 5-7 名，必须包含主角、关键配角与主要对手；每个人物语言风格必须不同。人物姓名必须原创。")
    user = (f"作品：{project.get('name')}，题材：{project.get('genre')}\n总编方案：{safe_json_dumps(plan, ensure_ascii=False)[:3500]}\n"
            f"世界观：{safe_json_dumps(bible, ensure_ascii=False)[:2500]}")
    res = await call_json(db, task_type="characters", agent="character_designer", system=system, user=user,
                          project_id=project["_id"], task_id=task_id, temperature=0.85, max_tokens=4000)
    await log_agent_run(db, project_id=project["_id"], task_id=task_id, agent="character_designer", status="success",
                        input_summary="创建人物档案与人物关系", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "character_designer", "characters")


async def plot_agent(db: Database, project: dict, plan: dict, bible: dict, characters: list[dict],
                     arcs: list[dict], existing_plans: list[dict], *, start_chapter: int, count: int,
                     task_id: str | None = None) -> dict:
    system = S("chapter_plan", "剧情 Agent，负责设计主线支线推进节奏、章节剧情计划、冲突与伏笔",
        '{"plans":[{"chapter_number":int,"title":str,"goal":str,"summary":str,'
        '"scenes":[{"index":int,"location":str,"characters":[str],"purpose":str,"conflict":str,"outcome":str}],'
        '"key_events":[str],"character_focus":[str],'
        '"foreshadow_actions":[{"action":"plant|advance|payoff","title":str,"description":str}],'
        '"ending_hook":str}]}',
        "每章计划必须推动主线，场景必须有冲突与结果，禁止与前文已发生事件重复。"
        + CHAPTER_TITLE_RULES)
    char_brief = [{"name": c.get("name"), "role": c.get("role"), "personality": c.get("personality")} for c in characters]
    user = (f"作品：{project.get('name')}，题材：{project.get('genre')}\n总体大纲：{(plan.get('total_outline') or project.get('total_outline') or '')[:2000]}\n"
            f"主线：{safe_json_dumps(plan.get('main_arc'), ensure_ascii=False)[:1000]}\n支线：{safe_json_dumps(plan.get('sub_arcs'), ensure_ascii=False)[:800]}\n"
            f"人物：{safe_json_dumps(char_brief, ensure_ascii=False)[:1200]}\n"
            f"未解决冲突：{safe_json_dumps(bible.get('unresolved_conflicts', []), ensure_ascii=False)[:600]}\n"
            f"已有剧情弧：{safe_json_dumps([{'title': a.get('title'), 'progress': a.get('progress')} for a in arcs], ensure_ascii=False)[:600]}\n"
            f"已有章节计划摘要：{safe_json_dumps([{'n': p.get('chapter_number'), 'summary': p.get('summary')} for p in existing_plans[-8:]], ensure_ascii=False)[:1500]}\n"
            f"请从第 {start_chapter} 章开始，连续生成 {count} 章的章节计划（章节号 {start_chapter} 到 {start_chapter + count - 1}）。")
    res = await call_json(db, task_type="plot_plan", agent="plot_planner", system=system, user=user,
                          project_id=project["_id"], task_id=task_id, temperature=0.85, max_tokens=5000)
    await log_agent_run(db, project_id=project["_id"], task_id=task_id, agent="plot_planner", status="success",
                        input_summary=f"生成第{start_chapter}章起的{count}章计划", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "plot_planner", "plot_plan")


async def plan_novel(db: Database, project_id: str, *, task_id: str | None = None,
                     plan_chapters: int | None = None) -> dict:
    """策划入口：项目级认领锁防并发策划重复调用模型/互相覆盖。

    同一 task_id 重入（断点恢复）可续用自己的认领；其他执行体持有
    未过期认领时拒绝（任务失败可重试），认领过期（30 分钟）可抢占。
    """
    from datetime import timedelta as _td
    claim = new_id("planclaim_")
    stale_before = now() - _td(minutes=30)
    _claim_or = [{"plan_claim": None}, {"plan_claim": {"$exists": False}},
                 {"plan_claim.at": {"$lt": stale_before}}]
    if task_id:
        _claim_or.append({"plan_claim.task_id": task_id})
    claimed = await db.col("projects").find_one_and_update(
        {"_id": project_id, "$or": _claim_or},
        {"$set": {"plan_claim": {"token": claim, "task_id": task_id,
                                 "at": now()}}})
    if claimed is None:
        if not await db.col("projects").find_one({"_id": project_id}, {"_id": 1}):
            raise ValueError("项目不存在")
        raise ValueError("该项目策划正在进行中，请勿重复提交")
    try:
        return await _plan_novel_inner(db, project_id, task_id=task_id,
                                       plan_chapters=plan_chapters)
    finally:
        await db.col("projects").update_one(
            {"_id": project_id, "plan_claim.token": claim},
            {"$set": {"plan_claim": None, "updated_at": now()}})


async def _plan_novel_inner(db: Database, project_id: str, *, task_id: str | None = None,
                     plan_chapters: int | None = None) -> dict:
    """总编 -> 世界观 -> 人物 -> 主线/支线 -> 前 N 章计划。幂等：已存在则跳过对应步骤。"""
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    settings = await db.get_settings()
    n_plan = int(plan_chapters or settings.get("initial_plan_chapters", 6))
    bible = await db.col("story_bibles").find_one({"project_id": project_id})
    plan = (bible or {}).get("plan") or {}
    if not plan:
        plan = await chief_editor_agent(db, project, task_id)
        plan_attribution = plan.pop("_model_attribution", None)
        # 防覆盖：人工/并发已写大纲时不覆盖（仅大纲为空才写）
        await db.col("projects").update_one(
            {"_id": project_id,
             "$or": [{"total_outline": None}, {"total_outline": ""},
                     {"total_outline": {"$exists": False}}]},
            {"$set": {
                "total_outline": plan.get("total_outline", ""),
                "style_guide": plan.get("style_guide", ""),
                "core_conflict": plan.get("core_conflict", ""),
                "core_positioning": plan.get("core_positioning", ""),
                "opening_hook": plan.get("opening_hook", ""),
                "target_chapters": int(plan.get("target_chapters")
                                       or project.get("target_chapters") or 200),
                "plan_attribution": plan_attribution,
                "updated_at": now()}})
        if bible:
            _r = await db.col("story_bibles").update_one(
                {"project_id": project_id,
                 "$or": [{"plan": None}, {"plan": {}},
                         {"plan": {"$exists": False}}]},
                {"$set": {"plan": plan, "plan_attribution": plan_attribution,
                          "updated_at": now()}})
            if _r.matched_count == 0:
                bible = await db.col("story_bibles").find_one(
                    {"project_id": project_id})
                plan = (bible or {}).get("plan") or plan
        else:
            try:
                await db.col("story_bibles").insert_one({
                    "_id": new_id("bible_"), "project_id": project_id, "plan": plan,
                    "plan_attribution": plan_attribution, "world_background": "",
                    "power_system": "", "rules": [], "locations": [],
                    "organizations": [], "history": [],
                    "style_guide": plan.get("style_guide", ""),
                    "unresolved_conflicts": [], "facts": [],
                    "version": 1, "created_at": now(), "updated_at": now()})
            except DuplicateKeyError:
                pass  # 并发已建 bible，复用不覆盖
            bible = await db.col("story_bibles").find_one({"project_id": project_id})
            if bible and bible.get("plan"):
                plan = bible["plan"]
    # 大纲分卷同步成分卷管理（人工分卷不覆盖；失败不阻断策划）
    try:
        await sync_volumes_from_plan(db, project_id, plan.get("volume_plan"))
    except Exception:
        pass
    if not bible.get("world_background") and not bible.get("rules"):
        wb = await world_builder_agent(db, project, plan, task_id)
        wb_attribution = wb.pop("_model_attribution", None)
        await db.col("story_bibles").update_one(
            {"project_id": project_id, "version": bible.get("version", 1)},
            {"$set": {
                **{k: wb.get(k) for k in ("world_background", "power_system", "rules", "locations", "organizations",
                                          "history", "style_guide", "unresolved_conflicts")},
                "society": wb.get("society", ""), "bible_attribution": wb_attribution,
                "version": int(bible.get("version", 1)) + 1, "updated_at": now()}})
        bible = await db.col("story_bibles").find_one({"project_id": project_id})
    chars = [c async for c in db.col("characters").find({"project_id": project_id})]
    # 人物规划先落 bible.planned_characters 再逐个插入：重名去重、单条冲突跳过；
    # 中途失败重试时按规划补齐缺失人物，不重复调用模型、不覆盖已有/手工人物。
    planned = (bible or {}).get("planned_characters") or None
    if planned is None and not chars:
        planned = await character_agent(db, project, plan, bible, task_id)
        planned_attribution = planned.pop("_model_attribution", None)
        _pr = await db.col("story_bibles").update_one(
            {"project_id": project_id,
             "$or": [{"planned_characters": None},
                     {"planned_characters": {"$exists": False}}]},
            {"$set": {"planned_characters": planned,
                      "characters_attribution": planned_attribution,
                      "updated_at": now()}})
        if _pr.matched_count == 0:
            _b = await db.col("story_bibles").find_one({"project_id": project_id})
            planned = (_b or {}).get("planned_characters") or planned
    if planned:
        existing_names = {c.get("name") for c in chars}
        seen_names: set[str] = set()
        for i, c in enumerate((planned.get("characters") or [])[:8]):
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or f"人物{i+1}").strip()[:30]
            if not name or name in seen_names or name in existing_names:
                continue
            seen_names.add(name)
            st = c.get("initial_state") or {}
            try:
                importance = int(c.get("importance", 5) or 5)
            except (TypeError, ValueError):
                importance = 5
            try:
                await db.col("characters").insert_one({
                    "_id": new_id("char_"), "project_id": project_id, "name": name,
                    "role": c.get("role", "配角"), "gender": c.get("gender", ""), "age": str(c.get("age", "")),
                    "identity": c.get("identity", ""), "appearance": c.get("appearance", ""),
                    "personality": c.get("personality", ""), "motivation": c.get("motivation", ""),
                    "speech_style": c.get("speech_style", ""), "abilities": c.get("abilities", ""),
                    "flaws": c.get("flaws", ""), "growth_arc": c.get("growth_arc", ""),
                    "importance": max(1, min(10, importance)),
                    "current_state": {"location": st.get("location", ""), "condition": st.get("condition", "正常"),
                                      "goal": st.get("goal", c.get("motivation", "")), "knowledge": [], "summary": ""},
                    "first_chapter": 1, "last_updated_chapter": 0, "version": 1,
                    "model_attribution": (planned.get("_model_attribution")
                                          or (bible or {}).get("characters_attribution")),
                    "created_at": now(), "updated_at": now()})
                existing_names.add(name)
            except DuplicateKeyError:
                continue  # 并发/重试已插入同名人物，跳过单条不整批失败
        names = existing_names
        for r in planned.get("relations", []) or []:
            if not isinstance(r, dict):
                continue
            if r.get("from") in names and r.get("to") in names and r.get("from") != r.get("to"):
                await db.col("character_relations").update_one(
                    {"project_id": project_id, "from_name": r["from"], "to_name": r["to"]},
                    {"$set": {"relation": r.get("relation", ""), "description": r.get("description", ""),
                              "since_chapter": 0, "updated_at": now()},
                     "$setOnInsert": {"_id": new_id("rel_"), "project_id": project_id,
                                      "from_name": r["from"], "to_name": r["to"], "created_at": now()}},
                    upsert=True)
        chars = [c async for c in db.col("characters").find({"project_id": project_id})]
    arcs = [a async for a in db.col("plot_arcs").find({"project_id": project_id})]
    if not any(a.get("arc_type") == "main" for a in arcs):
        main = plan.get("main_arc") or {}
        if main.get("title"):
            await db.col("plot_arcs").update_one(
                {"project_id": project_id, "arc_type": "main"},
                {"$setOnInsert": {
                    "_id": new_id("arc_"), "project_id": project_id,
                    "arc_type": "main", "title": main.get("title"),
                    "description": main.get("description", ""),
                    "status": "active", "progress": 0, "priority": 1,
                    "stages": main.get("stages", []), "start_chapter": 1,
                    "created_at": now(), "updated_at": now()}},
                upsert=True)
    _sub_titles = {a.get("title") for a in arcs if a.get("arc_type") == "sub"}
    for sa in plan.get("sub_arcs", []) or []:
        _t = sa.get("title", "支线")
        if _t in _sub_titles:
            continue
        await db.col("plot_arcs").update_one(
            {"project_id": project_id, "arc_type": "sub", "title": _t},
            {"$setOnInsert": {
                "_id": new_id("arc_"), "project_id": project_id,
                "arc_type": "sub", "title": _t,
                "description": sa.get("description", ""), "status": "active",
                "progress": 0, "priority": 5,
                "chapters": sa.get("chapters", ""), "start_chapter": 1,
                "created_at": now(), "updated_at": now()}},
            upsert=True)
        _sub_titles.add(_t)
    arcs = [a async for a in db.col("plot_arcs").find({"project_id": project_id})]
    existing = [p async for p in db.col("chapter_plans").find({"project_id": project_id}).sort("chapter_number", 1)]
    have = {p["chapter_number"] for p in existing}
    next_no = 1
    while next_no in have:
        next_no += 1
    need = [n for n in range(next_no, next_no + n_plan) if n not in have]
    if need:
        pp = await plot_agent(db, project, plan, bible, chars, arcs, existing, start_chapter=need[0], count=len(need),
                              task_id=task_id)
        pp_attribution = pp.pop("_model_attribution", None) if isinstance(pp, dict) else None
        saved = 0
        for p in (pp.get("plans") or [])[:len(need)]:
            try:
                cn = int(p.get("chapter_number"))
            except Exception:
                continue
            if cn not in need:
                continue
            await db.col("chapter_plans").update_one(
                {"project_id": project_id, "chapter_number": cn},
                {"$setOnInsert": {
                    "_id": new_id("plan_"), "project_id": project_id,
                    "chapter_number": cn, "status": "planned",
                    "title": p.get("title", f"第{cn}章"), "goal": p.get("goal", ""),
                    "summary": p.get("summary", ""), "scenes": p.get("scenes", []),
                    "key_events": p.get("key_events", []),
                    "character_focus": p.get("character_focus", []),
                    "foreshadow_actions": p.get("foreshadow_actions", []),
                    "ending_hook": p.get("ending_hook", ""),
                    "model_attribution": pp_attribution,
                    "created_at": now(), "updated_at": now()}}, upsert=True)
            saved += 1
        if saved == 0:
            raise LLMJsonError("剧情 Agent 未返回有效的章节计划")
    await db.col("projects").update_one(
        {"_id": project_id, "status": {"$in": ["draft", "planning", "writing"]}},
        {"$set": {"status": "writing", "updated_at": now()}})
    return {"project_id": project_id, "characters": len(chars), "arcs": len(arcs),
            "planned_chapters": [n for n in range(1, next_no + len(need)) if n in have or n in need]}


# ============ 场景计划 / 主笔 / 返工 ============
STRUCTURE_ROTATION = [
    ("冲突现场", "开场即冲突，中段反扑，结尾代价落地"),
    ("对白交锋", "关键对白推进，叙述只补动作细节"),
    ("证据链", "证据逐个出现逐个被质疑，最后闭环"),
    ("日常经营", "日常细节埋线，小事滚成大事"),
    ("代价抉择", "两难贯穿，抉择后代价兑现"),
    ("险境脱困", "被逼入险境，靠细节人情脱困留新威胁"),
    ("谈判博弈", "筹码交换推进，胜负在让步分寸"),
    ("悬念揭露", "新信息改变旧判断，结尾再抛一问"),
]


def structure_rotation(chapter_number: int, seed: str = "") -> dict:
    """可选结构建议（不强制轮换）：按章号错开给出一个参考结构。

    可完全不用；与本章计划逻辑冲突时以计划为准，禁止为套结构
    强行倒叙/误会/注水。
    """
    n = max(1, int(chapter_number or 1))
    # 以项目为种子错开起始结构，避免所有新书前三章同序同构
    offset = sum(seed.encode()) % len(STRUCTURE_ROTATION) if seed else 0
    idx = (offset + (n - 1) * 3) % len(STRUCTURE_ROTATION)
    name, desc = STRUCTURE_ROTATION[idx]
    prev = STRUCTURE_ROTATION[(offset + (n - 2) * 3) % len(STRUCTURE_ROTATION)][0] \
        if n > 1 else "无"
    return {"chapter_number": n, "name": name, "description": desc,
            "previous_name": prev,
            "instruction": f"【可选结构建议（不强制）】可参考「{name}」："
            f"{desc}。可完全不用，以本章计划与事件逻辑为准；"
            "禁止为套结构强行倒叙/制造误会/注水。"}


async def scene_plan_agent(db: Database, ctx: dict, task_id: str | None) -> dict:
    system = S("scene_plan", "主笔 Agent 的场景规划阶段，为本章设计 3-5 个有叙事作用的场景",
        '{"scenes":[{"index":int,"title":str,"location":str,"time":str,"characters":[str],"pov":str,'
        '"purpose":str,"conflict":str,"turning_point":str,"outcome":str}]}',
        "每个场景必须推进剧情、人物或信息；禁止无作用场景。")
    user = (context_as_prompt(ctx, profile="production") + "\n"
            + structure_rotation(ctx["chapter_number"], seed=str(ctx.get("project_id") or ""))["instruction"]
            + "\n请为本章设计场景计划。")
    res = await call_json(db, task_type="scene_plan", agent="writer", system=system, user=user,
                          project_id=ctx["project_id"], task_id=task_id, temperature=0.7, max_tokens=2000)
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="writer", status="success",
                        input_summary=f"第{ctx['chapter_number']}章场景计划", output=res["parsed"], llm=res,
                        extra={"stage": "scene_plan"})
    return _attach(res["parsed"], res, "writer", "scene_plan")


def _writer_rules(word_min: int, word_max: int) -> str:
    return (
        "写作要求：1) 必须写成完整的小说正文（场景、动作、对话、细节），禁止写成剧情梗概或大纲式叙述；"
        "2) 不得用空洞抒情、反复总结情绪、滥用心理独白凑字数；3) 不同人物说话方式必须符合其身份与语言风格；"
        "4) 不得重复上一章已经表达的信息，不得机械使用相同开头结尾；5) 不得修改既定世界观规则与人物当前状态"
        "（人物状态以上下文“人物当前状态”为准，例如重伤/昏迷/死亡的人物不能无解释地正常行动）；"
        "6) 每个场景必须有冲突或信息变化；7) 与本章计划一致并自然衔接上一章结尾；"
        f"8) 正文 {word_min}-{word_max} 字，使用中文全角标点，对白用中文引号“”、嵌套用‘’，禁止直引号；"
        "9) 降模板感（平台质量审核重点）：句长必须有变化，长句短句交错，禁止每段同一种节奏；"
        "对白口语化、带人物口头习惯，禁止书面腔对白；用具体细节（数字、物件、动作）代替抽象抒情；"
        "禁用套话：不禁/不由得/心中一震/嘴角微微上扬/眼中闪过一丝/深吸一口气/缓缓开口/淡淡地说道/"
        "就在这时/话音刚落/与此同时/仿佛/宛如/命运的齿轮等，每章最多偶现一两次；"
        "转折词（然而/于是/随后/接着）不要密布，靠事件本身推进；"
        "章首章末不要与上一章同一种句式，结尾留悬念不要总结收尾；"
        "10) 反模板化（预检清单是质量下限不是写作公式，禁止套黄金三章骨架千篇一律）："
        "开篇切入与章结构按本章事件自然选择（冲突现场/对白开场/结果前置等仅为可选参考，"
        "不强制轮换、不套固定骨架；避免与上一章完全同式即可）；"
        "主要人物各有口头禅与说话习惯，场景给具体生活细节（数字、物件、动作、小习惯），"
        "用作者自己的观察代替通用描写；"
        "分段要求：每段 1-3 句、通常不超过 200 字，"
        "人物对白独立成段，叙述与对白不得挤在同一大段，段落之间必须用空行分隔（禁止整章只有几个大段）；"
        "11) " + CHAPTER_TITLE_RULES
    )


PLAIN_TEXT_RULES = (
    "输出格式（纯文本，不要 JSON、不要 Markdown 代码围栏、不要任何解释）："
    "第一行写章节标题，格式为「标题：<标题>」；第二行起是小说正文。"
)


def parse_plain_chapter(raw: str, fallback_title: str,
                        allow_title: bool = True) -> tuple[str, str]:
    """解析纯文本正文：首行「标题：xxx」+ 正文。兼容模型仍返回 JSON 的情况。

    以 { 开头但解析不出字符串 content 视为模型输出失败（抛 ValueError），
    不把原始 JSON 当正文。短首行不再猜标题，避免吞掉短开篇段。
    """
    text = (raw or "").lstrip("\ufeff").strip()
    # 剥离围栏（含短前置解释语 + 围栏、语言名带连字符）。前置文字过长时
    # 视为正文本身，不剥离——否则围栏前的正文开头会被整段吞掉。
    m = re.search(r"```[a-zA-Z][\w-]*\s*\n(.*?)\n?```\s*$", text, re.S)
    if m and m.start() <= 30:
        text = m.group(1).strip()
    elif text.startswith("```"):
        text = re.sub(r"^```[\w-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    if text.startswith("{"):
        try:
            parsed = parse_json_loose(text)
        except Exception as e:
            raise ValueError(f"模型输出疑似截断 JSON，拒绝当正文：{e}") from e
        if isinstance(parsed, dict) and isinstance(parsed.get("content"), str) \
                and parsed["content"].strip():
            return (str(parsed.get("title") or fallback_title)[:60],
                    parsed["content"].strip())
        raise ValueError("模型输出 JSON 但无有效 content，拒绝当正文")
    lines = text.splitlines()
    title = fallback_title
    if not allow_title and lines:
        # 续写段不该带标题：模型仍输出「标题：」/「第N章 xxx」首行时剥离，
        # 避免标题行混进正文中间
        first = lines[0].strip().lstrip("#").strip()
        if re.match(r"^(?:标题|题目)\s*[:：]", first) or \
                re.match(r"^第[一二三四五六七八九十百\d]+章(?:\s|$|[:：])", first):
            lines = lines[1:]
    if allow_title and lines:
        # 标题只认明确「标题：/题目：」强信号（可带 Markdown # 前缀）；
        # 弱启发式（短首行猜标题）会吞正文首行/首句，一律不用。
        first = lines[0].strip().lstrip("#").strip()
        m = re.match(r"^(?:标题|题目)\s*[:：]\s*(.+)$", first)
        if m:
            title = m.group(1).strip()[:60] or fallback_title
            lines = lines[1:]
    content = "\n".join(lines).strip()
    return title, content


def _strip_overlap(content: str, more: str) -> str:
    """续写去重：找已有正文后缀与续写前缀的最长重叠（>=20 字）并去掉。

    只作用于续写段前缀，永不触碰已有正文（尤其正文开头）；重叠须留有
    非空续写余部才剥离，避免把整段续写误判为重复而删空。
    """
    max_k = min(len(content), len(more) - 1, 2000)
    for k in range(max_k, 19, -1):
        if content.endswith(more[:k]):
            return more[k:].lstrip()
    return more


async def _call_plain_chapter(db: Database, *, task_type: str, system: str, user: str,
                              ctx: dict, task_id: str | None, temperature: float,
                              word_min: int, fallback_title: str,
                              word_max: int = 0,
                              model_id: str | None = None,
                              call_limit_override: int | None = None) -> tuple[str, str, dict]:
    """纯文本正文调用：截断或字数不足时续写拼接，不整章重来。最多续写 3 次。

    解析失败/空正文重试一次；续写失败保留已有草稿交审查判定，不整章丢弃。
    """
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    title, content, res = fallback_title, "", {}
    calls: list[dict] = []
    for attempt in range(2):
        res = await call_llm(db, task_type=task_type, agent="writer", messages=messages,
                             project_id=ctx["project_id"], task_id=task_id,
                             temperature=temperature, max_tokens=8192,
                             model_id=model_id,
                             call_limit_override=call_limit_override)
        calls.append(res)
        try:
            title, content = parse_plain_chapter(res["content"], fallback_title)
        except ValueError:
            content = ""
        if content:
            break
        if attempt == 0:
            messages = messages + [{"role": "user", "content": (
                "上一次输出格式不对或为空。请严格按纯文本格式重新输出完整正文："
                "第一行「标题：<标题>」，第二行起正文，不要 JSON、不要围栏、不要解释。")}]
    if not content:
        raise LLMJsonError("模型未返回有效正文（空内容或截断 JSON）")
    continuations = 0
    while continuations < 3:
        words = count_cjk_words(content)
        truncated = res.get("finish_reason") == "length"
        if words >= word_min and not (truncated and (not word_max or words < word_max)):
            break
        if word_max and words >= word_max:
            break
        continuations += 1
        remaining = max(300, (word_max or word_min + 1500) - words)
        cont_messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": (
                "下面是本章已经写好的正文结尾部分，正文尚未写完（被截断或篇幅不足）。\n"
                f"【已写正文结尾】\n{content[-3000:]}\n"
                f"请从断点处自然续写，把本章写完整（全章目标 {word_min}"
                + (f"-{word_max}" if word_max else "") + " 字），"
                "只输出续写的正文纯文本，不要重复已写内容，不要标题，不要 JSON，不要解释。")},
        ]
        try:
            res = await call_llm(db, task_type=task_type, agent="writer",
                                 messages=cont_messages, project_id=ctx["project_id"],
                                 task_id=task_id, temperature=temperature,
                                 model_id=model_id,
                                 call_limit_override=call_limit_override,
                                 max_tokens=min(8192, max(1024, remaining * 2)))
            calls.append(res)
            _t, more = parse_plain_chapter(res["content"], title, allow_title=False)
        except (BudgetExceeded, CallLimitExceeded):
            raise  # 预算类异常必须上抛停批，不能吞掉当续写失败继续烧
        except Exception:
            break  # 续写失败保留已有草稿，交审查判定字数/完整性
        more = _strip_overlap(content.rstrip(), more.strip())
        if not more:
            break
        content = content.rstrip() + "\n\n" + more
    if calls:
        res = {**res, "_calls": calls}
    return title, content, res


async def writer_agent(db: Database, ctx: dict, scene_plan: dict, task_id: str | None,
                       model_id: str | None = None) -> dict:
    # model_id 仅分数趋势守卫开启「换备用模型」时由生产管线传入（默认关）
    settings = await db.get_settings()
    word_min = int(settings.get("word_count_min", 2000) or 2000)
    word_max = int(settings.get("word_count_max", 6000) or 6000)
    system = (f"【任务:chapter_draft】你是中文网络小说生产系统 Novel Factory 的主笔 Agent，"
              "负责根据故事圣经与场景计划创作章节正文。所有内容必须原创，禁止照搬任何已有作品。"
              + PLAIN_TEXT_RULES + _writer_rules(word_min, word_max))
    user = (context_as_prompt(ctx, profile="production") + "\n【场景计划】" + safe_json_dumps(scene_plan, ensure_ascii=False)[:2000]
            + "\n" + structure_rotation(ctx['chapter_number'], seed=str(ctx.get('project_id') or ''))["instruction"]
            + f"\n请创作第 {ctx['chapter_number']} 章完整正文。")
    title, content, res = await _call_plain_chapter(
        db, task_type="chapter_draft", system=system, user=user, ctx=ctx, task_id=task_id,
        temperature=0.9, word_min=word_min, word_max=word_max,
        fallback_title=f"第{ctx['chapter_number']}章", model_id=model_id)
    if not content:
        raise LLMJsonError("主笔 Agent 返回了空正文")
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="writer", status="success",
                        input_summary=f"第{ctx['chapter_number']}章正文草稿", output={"title": title,
                        "word_count": count_cjk_words(content)}, llm=res, extra={"stage": "draft"})
    return {"title": title, "content": content, "llm": res,
            "model_attribution": attribution_from_result(
                res, agent="writer", task_type="chapter_draft", stage="draft")}


async def reviser_agent(db: Database, ctx: dict, draft: str, issues: list[dict], round_no: int,
                        task_id: str | None, polish: bool = False) -> dict:
    settings = await db.get_settings()
    rework_min = int(settings.get("rework_word_count_min", 1200) or 1200)
    word_max = int(settings.get("word_count_max", 6000) or 6000)
    if polish:
        system = (f"【任务:polish_chapter】你是中文网络小说生产系统 Novel Factory 的主笔 Agent（润色提升阶段），"
                  "在不改变剧情事实、人物设定、伏笔、时间线与章节结构的前提下，根据审稿建议润色语言、"
                  "场景细节、节奏与阅读吸引力，输出完整润色正文。所有内容必须原创。"
                  + PLAIN_TEXT_RULES + _writer_rules(rework_min, word_max)
                  + f" 尽量落实审稿建议中的提升点，但不得新增或删改关键设定与已发生事实；"
                    f"润色后正文不得少于 {rework_min} 字（rework_word_count_min）。")
    else:
        system = (f"【任务:revise_chapter】你是中文网络小说生产系统 Novel Factory 的主笔 Agent（返工阶段），"
                  "根据审稿意见逐条修复问题并输出完整修订正文。所有内容必须原创。"
                  + PLAIN_TEXT_RULES + _writer_rules(rework_min, word_max)
                  + f" 必须逐条解决审稿意见中列出的问题，尤其是 critical/major 问题，同时保留原有优点；"
                    f"修订后正文不得少于 {rework_min} 字（rework_word_count_min）。")
    # 草稿过长时保留开头+结尾（中段省略并标注）：只给尾部会让模型从截断处
    # 续写，产出首句残缺的修订稿（如少字成「班了。」）。
    if len(draft) > 9000:
        draft_view = (draft[:3000] + "\n……（中段省略，返工时保留中段情节与信息）……\n"
                      + draft[-6000:])
    else:
        draft_view = draft
    # 审稿意见逐条编号、全量传入不截断（截断会丢问题导致返工漏改）；
    # 只保留必要字段压缩体积，条数再多也不丢。
    compact = [{"no": i + 1, "type": it.get("type"), "category": it.get("category"),
                "severity": it.get("severity"),
                "evidence": it.get("evidence"), "location": it.get("location"),
                "suggestion": it.get("suggestion"),
                **({"original": it.get("original"), "replacement": it.get("replacement")}
                   if it.get("original") else {})}
               for i, it in enumerate(issues or []) if isinstance(it, dict)]
    if polish:
        user = (context_as_prompt(ctx, profile="production") + f"\n【当前草稿】\n{draft_view}\n"
                f"【审稿建议（低分达标自动润色，共 {len(compact)} 条，请尽量落实）】\n"
                + safe_json_dumps(compact, ensure_ascii=False)
                + "\n请在保留原剧情、人物设定、已发生事实与伏笔的前提下润色提升上述方面，"
                  "不要新增或删改关键设定；"
                  "输出润色后的完整正文（不要只给修改片段），必须从第一句完整写起，不得从草稿中段或残句开始。")
    else:
        user = (context_as_prompt(ctx, profile="production") + f"\n【当前草稿】\n{draft_view}\n"
                f"【审稿意见（第{round_no}轮返工，共 {len(compact)} 条，须逐条关闭）】\n"
                + safe_json_dumps(compact, ensure_ascii=False)
                + "\n请逐条解决以上每一条审稿意见（尤其 critical/major 与错别字），"
                  "其中 category=continuity 的连续性问题必须优先修复：按 evidence 核对"
                  "时间线衔接（开篇时段须承接上一章结尾，不得时间倒流）、人物状态与"
                  "已发生事实，删除或改写与前章重复的段落；"
                  "修订稿中不得再出现意见 evidence 指出的原文问题；"
                  "输出修订后的完整正文（不要只给修改片段），必须从第一句完整写起，不得从草稿中段或残句开始。")
    fallback = (ctx.get("chapter_plan") or {}).get("title") or f"第{ctx['chapter_number']}章"
    title, content, res = await _call_plain_chapter(
        db, task_type="chapter_revise", system=system, user=user, ctx=ctx, task_id=task_id,
        temperature=0.85, word_min=rework_min, word_max=word_max, fallback_title=fallback)
    if not content:
        raise LLMJsonError("返工 Agent 返回了空正文" if not polish else "润色 Agent 返回了空正文")
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="writer", status="success",
                        input_summary=(f"第{ctx['chapter_number']}章低分达标自动润色"
                                       if polish else f"第{ctx['chapter_number']}章第{round_no}轮返工"),
                        output={"title": title, "word_count": count_cjk_words(content), "changes": []},
                        llm=res, extra={"stage": "polish" if polish else "revision", "round": round_no})
    return {"title": title, "content": content, "changes": [], "llm": res,
            "model_attribution": attribution_from_result(
                res, agent="writer", task_type="chapter_revise",
                stage="polish" if polish else "revision")}



async def detemplate_agent(db: Database, *, project_id: str, chapter: dict,
                           variant_suggestions: list[dict] | None = None,
                           opening_suggestions: list[str] | None = None,
                           forbidden_openings: list[str] | None = None,
                           round_no: int = 1,
                           task_id: str | None,
                           call_limit_override: int | None = None,
                           model_id: str | None = None,
                           attempt: int = 1,
                           diagnosis: list[dict] | None = None,
                           focus: str | None = None) -> dict:
    """存量去模板化结构重写：保留主线事实，换冲突推进与解决方式。

    2026-12-31 实证：只换措辞/句式的表面润色，83章2轮就绪度只涨2分。
    必须真正重排事件推进：换场景顺序、冲突推进方式、视角距离、
    爽点落点、解决方式，至少改三项；只换同义词视为不合格。
    """
    settings = await db.get_settings()
    word_max = int(settings.get("word_count_max", 6000) or 6000)
    orig_words = count_cjk_words(chapter.get("content") or "")
    word_min = max(800, int(orig_words * 0.75))
    diag_lines = "；".join(
        f"{d.get('category')}（证据：「{str(d.get('evidence') or '')[:60]}」）"
        for d in (diagnosis or [])) or "无明确分类问题，只做克制润色"
    system = ("【任务:detemplate_polish】你是中文网络小说主笔，做存量章节定向润色。"
              "铁律：主线事实、人物关系、伏笔、时间线、结局走向不变，"
              "不新增关键设定、不删关键事件；只针对诊断分类问题修改，"
              "没有问题的地方不要为了显得改过而重写。"
              "禁止为去模板强行倒叙、强行制造误会、强行注水拉长、"
              "强行换场景/换视角——结构变体只是参考，与本章原有逻辑"
              "不合时一律不用，顺着原有事件逻辑把问题改掉即可。"
              "所有内容必须原创。" + PLAIN_TEXT_RULES + _writer_rules(word_min, word_max))
    forbidden = "；".join(f"「{o}」" for o in (forbidden_openings or [])[:12]) or "无"
    user = (
        f"第{chapter.get('chapter_number')}章《{chapter.get('title') or ''}》"
        f"（定向润色第{round_no}轮）\n"
        f"【本章诊断分类（只改这些）】{diag_lines}\n"
        + (f"【可选结构建议（不强制，可完全不用）】"
         + "；".join(f"{v['name']}：{v['structure']}"
                     for v in (variant_suggestions or [])) + "\n"
         if variant_suggestions else "")
        + (f"【可选章首建议（不强制）】{'、'.join(opening_suggestions)}\n"
           if opening_suggestions else "")
        + (f"【避开同句式参考】已有章首：{forbidden}\n"
           if forbidden_openings else "")
        + "【修改要求】逐项消除诊断问题：套话删改成具体动作/细节；"
        "梗概式概括句改成场景展示（对白、动作、可核对数字）；"
        "句长段长拉开差距；对白口语化带人物口头禅；章末不要总结式收尾。"
        "不得注水：字数与原文接近（±25%），不新增无关情节凑字数；"
        "不得强行倒叙或制造误会改变事件因果。\n"
        + ("【开篇前三章专项】这是开篇打磨：第一章前500字优先给出抓手（冲突/损失/反常/悬念/人物处境任选其一，不强制统一开场结构）"
           "主角目标与期限在第一章可见，删设定"
           "倾倒只留与冲突相关的信息；前三章整体要有推进与追读理由，单章可留白或收束，不强制每章同构。保留主线事实与伏笔，只重排呈现顺序与"
           "详略，不新增关键设定。\n" if focus == "opening" else "")
        + ("【重试加严】上一稿未通过复审或不如原稿：这次只改诊断问题，"
           "其余段落尽量保留原稿表达，不要大面积重写。\n" if attempt > 1 else "")
        + f"【原文】\n{chapter.get('content') or ''}\n"
        "输出润色后的完整正文（不要只给片段），标题保持原标题，"
        "必须从第一句完整写起。")
    ctx = {"project_id": project_id,
           "chapter_number": chapter.get("chapter_number")}
    title, content, res = await _call_plain_chapter(
        db, task_type="detemplate_polish", system=system, user=user, ctx=ctx,
        task_id=task_id, temperature=0.9, word_min=word_min,
        word_max=max(word_max, int(orig_words * 1.3)),
        fallback_title=chapter.get("title") or f"第{chapter.get('chapter_number')}章",
        call_limit_override=call_limit_override, model_id=model_id)
    if not content:
        raise LLMJsonError("去模板化润色返回了空正文")
    await log_agent_run(
        db, project_id=project_id, task_id=task_id, agent="writer",
        status="success",
        input_summary=f"第{chapter.get('chapter_number')}章去模板化润色第{round_no}轮",
        output={"title": title, "word_count": count_cjk_words(content),
                "variant_suggestions_optional": bool(variant_suggestions)},
        llm=res, extra={"stage": "detemplate", "round": round_no})
    return {"title": title, "content": content, "llm": res,
            "model_attribution": attribution_from_result(
                res, agent="writer", task_type="detemplate_polish",
                stage="detemplate")}


QUALITY_DIMS = [("plot_advance", "情节推进"), ("character", "人物表现"), ("language", "语言自然度"),
                ("scene_detail", "场景细节"), ("readability", "阅读吸引力"), ("coherence", "前后连贯性")]


# ============ 分片审查/记忆（长章尾部不静默截断） ============
def _text_chunks(text: str, size: int) -> list[str]:
    """按段落边界分片，单段超长时硬切；保证全文覆盖、无静默截断。"""
    body = text or ""
    if len(body) <= size:
        return [body]
    chunks: list[str] = []
    cur = ""
    for para in re.split(r"(\n+)", body):
        if len(para) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            for i in range(0, len(para), size):
                chunks.append(para[i:i + size])
            continue
        if cur and len(cur) + len(para) > size:
            chunks.append(cur)
            cur = para
        else:
            cur += para
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()] or [body]


def _coverage(text: str, chunks: list[str], window: int) -> dict:
    return {"total_chars": len(text or ""), "reviewed_chars": sum(len(c) for c in chunks),
            "chunks": len(chunks), "window": window, "truncated": False}


def _chunk_note(idx: int, total: int) -> str:
    if total <= 1:
        return ""
    return (f"\n【分片审查】本章较长，已按段落分 {total} 片逐片审查；"
            f"以下为第 {idx + 1}/{total} 片，只审查/提取本片内容，"
            "不要因为看不到其他片而报内容缺失。\n")


_RISK_ORDER = {"无": 0, "低": 1, "未知": 2, "中": 3, "高": 4}


def _max_risk(risks: list[str]) -> str:
    return max(risks, key=lambda r: _RISK_ORDER.get(r, 2)) if risks else "未知"


async def quality_review_agent(db: Database, ctx: dict, text: str, title: str, *, task_id: str | None,
                               round_no: int, version_number: int,
                               call_limit_override: int | None = None) -> dict:
    system = S("quality_review", "质量审查 Agent，独立审稿人，六维度评分并给出原文证据",
        '{"scores":{"plot_advance":0-100,"character":0-100,"language":0-100,"scene_detail":0-100,'
        '"readability":0-100,"coherence":0-100},'
        '"issues":[{"type":"剧情逻辑|人物一致性|语言质量|错别字|重复表达|章节结构|内容完整性|设定矛盾|时间线矛盾",'
        '"category":"typo|continuity|other","severity":"critical|major|minor","evidence":"必须引用原文句子","location":"段落/位置",'
        '"original":"错别字类必填：原文错处片段（逐字照抄）","replacement":"错别字类必填：改后片段",'
        '"suggestion":"具体修改建议；错别字类必须写成「原文片段」→「改后片段」"}],'
        '"summary":str}',
        "必须逐条对照上下文中的人物当前状态、时间线、已发生事实、本章计划进行检查，发现矛盾必须指出并引用原文证据；"
        "时间线矛盾/时间倒流、人物状态（死亡/受伤/位置/能力）不一致、剧情与前章重复或矛盾、"
        "世界观规则违反属于连续性硬伤，必须标 category=continuity、severity 至少 major，"
        "evidence 引用本章原文并在 suggestion 写明与前文哪处冲突及如何衔接；"
        "铺垫不足、伏笔优化、节奏建议不是连续性问题，标 category=other，不要误标 continuity；"
        "必须核查正文首尾完整性：首句是否残缺少字（如以残词/闭合标点开头、孤立短句后紧跟对话）、"
        "结尾是否截断，发现即以内容完整性问题指出并引用原文；"
        "必须逐字校对全文：错别字/别字（如「折成方胜」应为「折成方形」）、漏字、多字、"
        "的/得/地误用、标点误用（直引号、引号不配对、句读错位）逐处单独列 issue，"
        "type=错别字、category=typo，evidence 引用含错处的原文句子，original 逐字照抄错处片段、"
        "replacement 给改后片段，suggestion 写「原文片段」→「改后片段」；"
        "单个错别字标 minor，多处错别字或错字影响理解标 major；人名/地名/自创术语不要误报为错别字；"
        "不得只给笼统评分。没有问题时 issues 为空数组。"
        "严重程度校准：只有导致剧情无法成立、核心设定/人物状态被推翻的致命硬伤才标 critical；"
        "数值细节、表述瑕疵、节奏或伏笔优化建议标 major 或 minor，不要标 critical。"
        "必须检查模板化/AI味：套话词密度、句式重复、段落节奏雷同、对白书面腔、抽象抒情代替具体细节，"
        "发现以 type=模板化表达 指出并引用原文，套话密布或全章同节奏标 major；"
        "开篇前500字无冲突/疑问、章末平收无钩子以 type=章节结构 指出；"
        "总分>=85 且无致命硬伤、连续性 major 即视为达到可发布标准，普通 major/minor 不应影响是否通过。")
    chunks = _text_chunks(text, 9000)
    weighted = {key: 0.0 for key, _ in QUALITY_DIMS}
    total_weight = 0
    all_issues: list[dict] = []
    summaries: list[str] = []
    last_res: dict = {}
    ok_calls: list[dict] = []
    for idx, chunk in enumerate(chunks):
        user = (context_as_prompt(ctx) + _chunk_note(idx, len(chunks))
                + f"\n【待审章节】《{title}》\n{chunk}\n"
                f"请审查以上章节（第 {round_no} 轮审稿），严格输出 JSON。")
        parsed = None
        for attempt in range(2):
            res = await call_json(db, task_type="quality_review", agent="quality_reviewer",
                                  system=system, user=user, project_id=ctx["project_id"],
                                  task_id=task_id, temperature=0.2, max_tokens=6000,
                                  call_limit_override=call_limit_override)
            last_res = res
            candidate = res["parsed"]
            raw_scores = candidate.get("scores") if isinstance(candidate, dict) else None
            # 分数校验：非 dict/缺维度/非数值/NaN/Infinity 一律视为解析失败重试，
            # 不得按 0 分误杀（缺维度不当 0 分）
            valid = isinstance(raw_scores, dict) and all(
                key in raw_scores and not isinstance(raw_scores[key], bool)
                and isinstance(raw_scores[key], (int, float))
                and math.isfinite(float(raw_scores[key]))
                and 0 <= float(raw_scores[key]) <= 100
                for key, _ in QUALITY_DIMS)
            chunk_issues = None
            if valid:
                try:
                    # 畸形 issues/未知 severity fail-closed 重试，不降级放行
                    chunk_issues = validate_review_issues(
                        candidate.get("issues"), field="issues")
                except ReviewValidationError:
                    valid = False
            if valid:
                parsed = candidate
                ok_calls.append(res)
                parsed["_validated_issues"] = verify_evidence(chunk_issues, chunk)
                break
            user = user + ("\n上一次输出无效（scores 缺失/非数值/越界，或 issues 畸形/"
                           "severity 未知）。请重新输出完整 JSON：scores 六维度 0-100 数字，"
                           "issues 为数组且每条 severity 只能是 critical/major/minor，"
                           "evidence 必须逐字引用原文。")
        if parsed is None:
            raise LLMJsonError("质量审查输出无效（scores/issues 畸形或 severity 未知），拒绝猜测判定")
        weight = max(1, len(chunk))
        total_weight += weight
        for key, _label in QUALITY_DIMS:
            weighted[key] += max(0.0, min(100.0, float(parsed["scores"][key]))) * weight
        all_issues.extend(parsed.get("_validated_issues") or [])
        if parsed.get("summary"):
            summaries.append(str(parsed["summary"]))
    scores = {key: round(weighted[key] / total_weight, 1) for key, _ in QUALITY_DIMS}
    total = round(sum(scores.values()) / len(QUALITY_DIMS), 1)
    issues = merge_issues(all_issues)
    for it in issues:
        it.setdefault("type", "其他")
        it.setdefault("evidence", "")
        it.setdefault("location", "")
        it.setdefault("suggestion", "")
    coverage = _coverage(text, chunks, 9000)
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="quality_reviewer", status="success",
                        input_summary=f"第{ctx['chapter_number']}章 v{version_number} 第{round_no}轮质量审查",
                        output={"scores": scores, "total": total, "issues": issues, "coverage": coverage},
                        llm=last_res)
    return {"scores": scores, "llm_total": total, "issues": issues,
            "summary": "；".join(summaries), "coverage": coverage, "llm": last_res,
            "model_attribution": merge_attributions(
                [attribution_from_result(c, agent="quality_reviewer",
                                         task_type="quality_review")
                 for c in ok_calls],
                agent="quality_reviewer", task_type="quality_review")}


async def originality_review_agent(db: Database, ctx: dict, text: str, *, task_id: str | None,
                                   round_no: int, version_number: int, compare_docs: list[dict],
                                   sources: list[dict] | None = None,
                                   call_limit_override: int | None = None) -> dict:
    system = S("originality_review", "原创性审查 Agent，检查项目内章节重复、跨项目相似、引用来源与过度借鉴",
        '{"risk_level":"低|中|高","similarities":[{"source":str,"evidence":str,"similarity":str}],'
        '"issues":[{"type":str,"severity":"critical|major|minor","evidence":str,"suggestion":str}],"summary":str}',
        "检测结果不是绝对原创证明，不得声称绝对原创；不得以规避平台 AI 检测为目标。")
    # 长篇原创性补短故事候选：调用方 compare_docs 只有长篇章节，
    # 这里再与短故事库比对，确定性 major 随审查结果返回由判定层
    # 硬阻断（短故事查长篇在 short_story 侧已有，两边对齐）。
    settings = await db.get_settings()
    short_orig = await short_story_originality(
        db, text,
        threshold=float(settings.get("originality_cross_threshold", 0.55)))
    compare_docs = list(compare_docs or []) + short_orig["compare_docs"]
    chunks = _text_chunks(text, 8000)
    risks: list[str] = []
    similarities: list = []
    all_issues: list[dict] = []
    summaries: list[str] = []
    last_res: dict = {}
    ok_calls: list[dict] = []
    for idx, chunk in enumerate(chunks):
        user = (context_as_prompt(ctx, profile="slim") + _chunk_note(idx, len(chunks))
                + f"\n【待检章节 v{version_number} 第{round_no}轮】\n{chunk}\n"
                f"【系统相似度初筛（8-gram 片段重合）】{safe_json_dumps(compare_docs[:6], ensure_ascii=False)[:1500]}\n"
                f"【已知来源引用记录】{safe_json_dumps((sources or [])[:10], ensure_ascii=False)[:800]}\n请输出原创性审查 JSON。")
        parsed = None
        chunk_issues: list[dict] = []
        for attempt in range(2):
            res = await call_json(db, task_type="originality_review", agent="originality_reviewer", system=system,
                                  user=user, project_id=ctx["project_id"], task_id=task_id, temperature=0.2, max_tokens=5000,
                                  call_limit_override=call_limit_override)
            last_res = res
            candidate = res["parsed"] if isinstance(res["parsed"], dict) else {}
            try:
                # 坏结构 fail-closed：risk 未知/issues 畸形/similarities 非列表一律重试后抛错
                if strict_risk(candidate.get("risk_level")) is None:
                    raise ReviewValidationError(
                        f"risk_level 未知：{candidate.get('risk_level')!r}")
                chunk_issues = validate_review_issues(
                    candidate.get("issues"), field="issues")
                if not isinstance(candidate.get("similarities"), list):
                    raise ReviewValidationError("similarities 不是列表")
                if any(not isinstance(x, dict) for x in candidate["similarities"]):
                    raise ReviewValidationError("similarities 含非对象条目")
            except ReviewValidationError:
                user = user + ("\n上一次输出结构无效。请重新输出：risk_level 只能是低/中/高，"
                               "issues/similarities 为数组，severity 只能是 critical/major/minor，"
                               "evidence 必须逐字引用原文。")
                continue
            parsed = candidate
            ok_calls.append(res)
            break
        if parsed is None:
            raise LLMJsonError("原创性审查输出结构无效（risk/issues 畸形），拒绝猜测判定")
        risks.append(strict_risk(parsed.get("risk_level")))
        similarities.extend(parsed["similarities"])
        all_issues.extend(verify_evidence(chunk_issues, chunk))
        if parsed.get("summary"):
            summaries.append(str(parsed["summary"]))
    risk = _max_risk(risks)
    issues = merge_issues(all_issues, short_orig["issues"])
    if short_orig["issues"]:
        summaries.append("与短故事库存在确定性高度相似，须改写后复审")
    for s_ in short_orig["compare_docs"][:2]:
        if s_["score"] > 0:
            similarities.append({
                "source": f"短故事《{s_['title']}》",
                "evidence": f"8-gram 重合度 {s_['score']}",
                "similarity": str(s_["score"])})
    coverage = _coverage(text, chunks, 8000)
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="originality_reviewer",
                        status="success", input_summary=f"第{ctx['chapter_number']}章 v{version_number} 原创性审查",
                        output={"risk_level": risk, "issues": issues, "coverage": coverage,
                                "short_story_similarity": short_orig["similarity"]},
                        llm=last_res)
    return {"risk_level": risk, "similarities": similarities,
            "issues": issues, "summary": "；".join(summaries), "coverage": coverage, "llm": last_res,
            "short_story_similarity": short_orig["similarity"],
            "model_attribution": merge_attributions(
                [attribution_from_result(c, agent="originality_reviewer",
                                         task_type="originality_review")
                 for c in ok_calls],
                agent="originality_reviewer", task_type="originality_review")}


async def compliance_review_agent(db: Database, ctx: dict, text: str, *, task_id: str | None,
                                  round_no: int, version_number: int,
                                  prefilter_hits: list[dict] | None = None,
                                  call_limit_override: int | None = None) -> dict:
    system = S("compliance_review", "合规审查 Agent，独立执行且一票否决：法律法规、平台内容要求、未成年人保护、版权与人物侵权",
        '{"passed":bool,"risk_level":"无|低|中|高",'
        '"violations":[{"category":"法律法规|平台内容要求|未成年人保护|版权侵权|人物侵权|其他",'
        '"severity":"critical|major|minor","evidence":"引用原文","reason":str,"suggestion":str}],"summary":str}',
        "存在任何 critical 或 major 违规时必须 passed=false。依据中国法律法规与番茄小说平台通用内容规范审查；"
        "对无法确定的问题标注为 minor 并建议人工复核。")
    chunks = _text_chunks(text, 8000)
    risks: list[str] = []
    all_violations: list[dict] = []
    summaries: list[str] = []
    all_passed = True
    last_res: dict = {}
    ok_calls: list[dict] = []
    for idx, chunk in enumerate(chunks):
        user = (context_as_prompt(ctx, profile="slim") + _chunk_note(idx, len(chunks))
                + f"\n【待审章节 v{version_number} 第{round_no}轮】\n{chunk}\n"
                + (f"【系统初筛命中（须逐条核实并表态，命中不等于违规）】"
                   f"{safe_json_dumps(prefilter_hits, ensure_ascii=False)[:1500]}\n" if prefilter_hits else "")
                + "请输出合规审查 JSON。")
        parsed = None
        passed = None
        for attempt in range(2):
            res = await call_json(db, task_type="compliance_review", agent="compliance_reviewer", system=system,
                                  user=user, project_id=ctx["project_id"], task_id=task_id, temperature=0.1, max_tokens=5000,
                                  call_limit_override=call_limit_override)
            last_res = res
            candidate = res["parsed"] if isinstance(res["parsed"], dict) else {}
            # passed 归一化：字符串 "false" 不得被 bool() 判为 True；无法判定重试
            passed = normalize_bool(candidate.get("passed"))
            try:
                if strict_risk(candidate.get("risk_level")) is None:
                    raise ReviewValidationError(
                        f"risk_level 未知：{candidate.get('risk_level')!r}")
                chunk_violations = validate_review_issues(
                    candidate.get("violations"), field="violations")
            except ReviewValidationError:
                passed = None
                chunk_violations = []
            if passed is not None:
                parsed = candidate
                ok_calls.append(res)
                parsed["_validated_violations"] = verify_evidence(
                    chunk_violations, chunk)
                break
            user = user + ("\n上一次输出无效（passed 非布尔、risk_level 未知或 violations 畸形/"
                           "severity 未知）。请重新输出：passed 必须是 true/false，"
                           "risk_level 只能是无/低/中/高，severity 只能是 critical/major/minor，"
                           "evidence 必须逐字引用原文。")
        if parsed is None:
            raise LLMJsonError("合规审查输出无效（passed/risk/violations 畸形），拒绝猜测通过与否")
        risk = strict_risk(parsed.get("risk_level"))
        risks.append(risk)
        violations = parsed.get("_validated_violations") or []
        all_violations.extend(violations)
        # 风险高或存在 critical/major 违规时强制不通过，不信模型自报 passed
        if risk == "高" or any(v.get("severity") in ("critical", "major") for v in violations):
            passed = False
        all_passed = all_passed and bool(passed)
        if parsed.get("summary"):
            summaries.append(str(parsed["summary"]))
    risk = _max_risk(risks)
    violations = merge_issues(all_violations)
    coverage = _coverage(text, chunks, 8000)
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="compliance_reviewer",
                        status="success", input_summary=f"第{ctx['chapter_number']}章 v{version_number} 合规审查",
                        output={"passed": all_passed, "risk_level": risk, "violations": violations,
                                "coverage": coverage}, llm=last_res)
    return {"passed": all_passed, "risk_level": risk,
            "violations": violations, "summary": "；".join(summaries),
            "coverage": coverage, "llm": last_res,
            "model_attribution": merge_attributions(
                [attribution_from_result(c, agent="compliance_reviewer",
                                         task_type="compliance_review")
                 for c in ok_calls],
                agent="compliance_reviewer", task_type="compliance_review")}


# ============ 记忆管理 ============
_MEMORY_FIELDS = ("characters_appearing", "events", "character_changes", "timeline",
                  "foreshadow_changes", "facts", "unresolved_conflicts",
                  "new_characters")
_CHANGE_FIELDS = {"location", "condition", "goal", "knowledge", "relation",
                  "ability", "inventory", "injury", "age", "identity"}
_FORESHADOW_ACTIONS = {"plant", "advance", "resolve", "payoff"}


def validate_memory(parsed) -> dict:
    """记忆输出结构归一化校验；坏结构抛 ValueError（当解析失败重试，不落坏库）。"""
    if not isinstance(parsed, dict):
        raise ValueError("memory 输出不是 JSON 对象")
    out: dict[str, Any] = {"summary": str(parsed.get("summary") or "")}
    for field in _MEMORY_FIELDS:
        value = parsed.get(field, [])
        if value is None:
            value = []
        if not isinstance(value, list):
            raise ValueError(f"memory.{field} 不是列表")
        out[field] = value
    out["characters_appearing"] = [str(x) for x in out["characters_appearing"] if str(x).strip()]
    out["facts"] = [str(x) for x in out["facts"] if str(x).strip()]
    out["unresolved_conflicts"] = [str(x) for x in out["unresolved_conflicts"] if str(x).strip()]
    events = []
    for e in out["events"]:
        if isinstance(e, str) and e.strip():
            events.append({"event": e, "event_type": "其他", "characters": []})
        elif isinstance(e, dict) and str(e.get("event") or "").strip():
            events.append({"event": str(e["event"]),
                           "event_type": str(e.get("event_type") or "其他"),
                           "characters": [str(x) for x in (e.get("characters") or [])
                                          if isinstance(e.get("characters"), list)]})
        else:
            raise ValueError("memory.events 含无效条目")
    out["events"] = events
    changes = []
    for c in out["character_changes"]:
        if not isinstance(c, dict) or not str(c.get("character") or "").strip():
            raise ValueError("memory.character_changes 含无效条目")
        field = str(c.get("field") or "").strip().lower()
        if field not in _CHANGE_FIELDS:
            raise ValueError(f"memory.character_changes.field 非法：{field}")
        changes.append({"character": str(c["character"]).strip(), "field": field,
                        "from": str(c.get("from") or ""), "to": str(c.get("to") or ""),
                        "reason": str(c.get("reason") or "")})
    out["character_changes"] = changes
    timeline = []
    for t in out["timeline"]:
        if isinstance(t, str) and t.strip():
            timeline.append({"time_marker": "", "event": t})
        elif isinstance(t, dict) and str(t.get("event") or "").strip():
            timeline.append({"time_marker": str(t.get("time_marker") or ""),
                             "event": str(t["event"])})
        else:
            raise ValueError("memory.timeline 含无效条目")
    out["timeline"] = timeline
    foreshadows = []
    for f in out["foreshadow_changes"]:
        if not isinstance(f, dict) or not str(f.get("title") or "").strip():
            raise ValueError("memory.foreshadow_changes 含无效条目")
        action = str(f.get("action") or "").strip().lower()
        if action not in _FORESHADOW_ACTIONS:
            raise ValueError(f"memory.foreshadow_changes.action 非法：{action}")
        foreshadows.append({"title": str(f["title"]).strip(), "action": action,
                            "description": str(f.get("description") or "")})
    out["foreshadow_changes"] = foreshadows
    new_chars = []
    for c in out.get("new_characters") or []:
        if isinstance(c, str) and c.strip():
            new_chars.append({"name": c.strip(), "role": "配角", "identity": "",
                              "personality": "", "motivation": ""})
        elif isinstance(c, dict) and str(c.get("name") or "").strip():
            new_chars.append({
                "name": str(c["name"]).strip()[:30],
                "role": str(c.get("role") or "配角")[:20],
                "identity": str(c.get("identity") or "")[:200],
                "personality": str(c.get("personality") or "")[:200],
                "motivation": str(c.get("motivation") or "")[:200]})
        else:
            raise ValueError("memory.new_characters 含无效条目")
    out["new_characters"] = new_chars
    return out


def _merge_memory(parts: list[dict]) -> dict:
    merged: dict[str, Any] = {"summary": "；".join(p["summary"] for p in parts if p.get("summary"))}
    for field in _MEMORY_FIELDS:
        seen: set[str] = set()
        items = []
        for part in parts:
            for item in part.get(field) or []:
                key = json.dumps(item, ensure_ascii=False, sort_keys=True) \
                    if not isinstance(item, str) else item
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)
        merged[field] = items
    return merged


async def memory_agent(db: Database, ctx: dict, text: str, title: str, *, task_id: str | None) -> dict:
    system = S("memory_extract", "记忆管理 Agent，从已通过审查的章节中提取结构化事实并更新长期记忆",
        '{"summary":str,"characters_appearing":[str],'
        '"new_characters":[{"name":str,"role":str,"identity":str,"personality":str,"motivation":str}],'
        '"events":[{"event":str,"event_type":"主线|支线|人物|伏笔|其他","characters":[str]}],'
        '"character_changes":[{"character":str,"field":"location|condition|goal|knowledge|relation|ability|inventory|injury|age|identity","from":str,"to":str,"reason":str}],'
        '"timeline":[{"time_marker":str,"event":str}],'
        '"foreshadow_changes":[{"title":str,"action":"plant|advance|resolve","description":str}],'
        '"facts":[str],"unresolved_conflicts":[str]}',
        "只提取正文中明确发生的事实；character_changes 必须如实反映本章结束时人物状态变化"
        "（位置/状态/目标/已知信息/关系/能力增减/物品得失/伤势/年龄/身份变化，condition 只写单一状态、"
        "伤势用 injury 单独记录不要互相覆盖）；本章新出场且此前未建档的人物填入 new_characters。")
    chunks = _text_chunks(text, 9000)
    parts: list[dict] = []
    last_res: dict = {}
    ok_calls: list[dict] = []
    for idx, chunk in enumerate(chunks):
        user = (context_as_prompt(ctx) + _chunk_note(idx, len(chunks))
                + f"\n【已定稿章节】《{title}》\n{chunk}\n"
                f"请提取第 {ctx['chapter_number']} 章的记忆更新 JSON。")
        validated = None
        for attempt in range(2):
            res = await call_json(db, task_type="memory_extract", agent="memory_manager", system=system, user=user,
                                  project_id=ctx["project_id"], task_id=task_id, temperature=0.2, max_tokens=4000)
            last_res = res
            try:
                validated = validate_memory(res["parsed"])
                ok_calls.append(res)
                break
            except ValueError as e:
                user = user + (f"\n上一次输出结构无效（{e}）。请严格按给定 JSON 结构重新输出，"
                               "列表字段必须是数组，character_changes.field 只能是 "
                               "location/condition/goal/knowledge/relation/ability/inventory/injury/age/identity。")
        if validated is None:
            raise LLMJsonError("记忆提取输出结构无效，拒绝落坏库")
        parts.append(validated)
    merged = _merge_memory(parts)
    merged["coverage"] = _coverage(text, chunks, 9000)
    merged["_model_attribution"] = merge_attributions(
        [attribution_from_result(c, agent="memory_manager",
                                 task_type="memory_extract") for c in ok_calls],
        agent="memory_manager", task_type="memory_extract")
    await log_agent_run(db, project_id=ctx["project_id"], task_id=task_id, agent="memory_manager", status="success",
                        input_summary=f"第{ctx['chapter_number']}章记忆提取", output=merged, llm=last_res)
    return merged



# ============ 发布管理 ============
async def publishing_meta_agent(db: Database, project: dict, chapters: list[dict], task_id: str | None = None) -> dict:
    system = S("publishing_meta", "发布管理 Agent，生成番茄小说平台发布用的书名、简介与标签，并检查合规与吸引力",
        '{"title":str,"description":str,"tags":[str],'
        '"title_candidates":[str],"description_candidates":[str],'
        '"cover_prompt":str,"cover_negative_prompt":str,'
        '"checklist":{"title_ok":bool,"description_ok":bool,"tags_ok":bool},"notes":str}',
        "书名 6-15 字，简介 100-200 字，标签 3-5 个；不得夸大或使用违规词。"
        "另给 5 个风格不同的书名候选（爽点直给/悬念/人物处境/反差/口语化各一，"
        "含首选 title）、3 个简介候选（钩子版/爽点版/情感版，含首选 description）；"
        "cover_prompt 给可直接粘贴生图工具的中文封面提示词：主角形象、场景、"
        "配色、构图、书名大字排版位置、番茄竖版封面比例；"
        "cover_negative_prompt 写不要出现的元素（水印/多余文字/畸形手等）。")
    user = (f"作品：{project.get('name')}，题材：{project.get('genre')}\n简介：{project.get('description')}\n"
            f"章节摘要：{safe_json_dumps([{'n': c.get('chapter_number'), 'title': c.get('title'), 'summary': c.get('summary')} for c in chapters], ensure_ascii=False)[:2500]}")
    res = await call_json(db, task_type="publishing_meta", agent="publishing_manager", system=system, user=user,
                          project_id=project["_id"], task_id=task_id, temperature=0.6, max_tokens=1500)
    await log_agent_run(db, project_id=project["_id"], task_id=task_id, agent="publishing_manager", status="success",
                        input_summary="生成发布元数据", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "publishing_manager", "publishing_meta")


# ============ 运营分析 ============
async def ops_analyst_agent(db: Database, project: dict, metrics: list[dict], cost_summary: dict,
                            task_id: str | None = None) -> dict:
    system = S("ops_advice", "运营分析 Agent，只依据真实导入的数据给出创作调整建议，数据不足时明确说明未知",
        '{"summary":str,"findings":[{"metric":str,"observation":str,"evidence":str}],'
        '"suggestions":[{"area":"题材|节奏|人物|更新|成本","advice":str,"reason":str,"priority":"高|中|低"}]}',
        "禁止编造阅读量、留存或收益；没有数据就回答“数据未知，无法判断”。")
    user = (f"作品：{project.get('name')}，题材：{project.get('genre')}\n实际运营数据：{safe_json_dumps(metrics, ensure_ascii=False)[:4000]}\n"
            f"成本汇总：{safe_json_dumps(cost_summary, ensure_ascii=False)[:1000]}")
    res = await call_json(db, task_type="ops_analysis", agent="ops_analyst", system=system, user=user,
                          project_id=project["_id"], task_id=task_id, temperature=0.3, max_tokens=2500)
    await log_agent_run(db, project_id=project["_id"], task_id=task_id, agent="ops_analyst", status="success",
                        input_summary="基于真实数据分析并给出建议", output=res["parsed"], llm=res)
    return _attach(res["parsed"], res, "ops_analyst", "ops_analysis")
