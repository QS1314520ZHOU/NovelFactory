"""长篇分数趋势守卫：连降自动诊断并切换生产策略（Qin 确认）。

只挂长篇项目章节生产，短故事单篇不适用。分数复用审查落库数据
（reviews 六维度 + 章节归档 stats 最终分），缺数据章节跳过、不编造。

触发（设置可配置）：连续 N 章总分严格下降 / 近 W 章均分较此前 W 章
下降 >= 阈值 / 关键维度连续 N 章下降。单章噪声（跌一章就回升）不触发。
触发后落诊断记录（同一触发窗口幂等），下一章生产自动应用策略并留痕；
观察 2 章回升解除，未回升升级策略，但不停链、不等人工、不隔离。
"""
from __future__ import annotations

import math
import statistics

from . import checks
from .db import Database, DuplicateKeyError
from .utils import new_id, now, serialize, shingle_hashes

QUALITY_DIMS = [("plot_advance", "情节推进"), ("character", "人物表现"),
                ("language", "语言自然度"), ("scene_detail", "场景细节"),
                ("readability", "阅读吸引力"), ("coherence", "前后连贯性")]
DIM_LABELS = dict(QUALITY_DIMS)
KEY_DIMS = ("plot_advance", "readability", "coherence")
ARCHIVED_STATUSES = ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"]

STATUS_CN = {"observing": "观察中", "resolved": "已解除", "disabled": "已关闭",
             "normal": "正常", "no_data": "暂无分数数据"}


def guard_settings(settings: dict) -> dict:
    return {
        "enabled": bool(settings.get("score_guard_enabled", True)),
        "decline_chapters": max(2, int(settings.get("score_guard_decline_chapters") or 3)),
        "mean_window": max(2, int(settings.get("score_guard_mean_window") or 5)),
        "mean_drop_threshold": float(settings.get("score_guard_mean_drop_threshold")
                                     if settings.get("score_guard_mean_drop_threshold") is not None else 3.0),
        "observation_chapters": max(1, int(settings.get("score_guard_observation_chapters") or 2)),
        "switch_backup_model": bool(settings.get("score_guard_switch_backup_model", False)),
    }


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) and 0 < f <= 100 else None


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _decline_run(values: list[float]) -> int:
    """尾部严格下降的连续章数：[90,88,86] -> 3；[90,88,89] -> 1。"""
    if not values:
        return 0
    run = 1
    for i in range(len(values) - 1, 0, -1):
        if values[i] < values[i - 1]:
            run += 1
        else:
            break
    return run


async def collect_score_points(db: Database, project_id: str,
                               upto_chapter: int | None = None) -> list[dict]:
    """每章最终质量分与六维度：归档章节 stats 为最终选优口径，
    缺 stats 时回退该章最新 LLM 审查；两者皆无的章节跳过。"""
    q: dict = {"project_id": project_id, "status": {"$in": ARCHIVED_STATUSES}}
    if upto_chapter is not None:
        q["chapter_number"] = {"$lte": int(upto_chapter)}
    chapters = [c async for c in db.col("chapters").find(q).sort("chapter_number", 1)]
    if not chapters:
        return []
    reviews_by_chapter: dict[int, list[dict]] = {}
    async for r in db.col("reviews").find(
            {"project_id": project_id, "source": "llm+deterministic",
             "total": {"$gt": 0}}).sort("created_at", 1):
        cn = r.get("chapter_number")
        if isinstance(cn, int):
            reviews_by_chapter.setdefault(cn, []).append(r)
    points = []
    for ch in chapters:
        cn = ch.get("chapter_number")
        if not isinstance(cn, int):
            continue
        stats = ch.get("stats") or {}
        total = _num(stats.get("total_score"))
        scores = stats.get("scores") if isinstance(stats.get("scores"), dict) else {}
        rounds = reviews_by_chapter.get(cn, [])
        if total is None and rounds:
            total = _num(rounds[-1].get("total"))
            scores = rounds[-1].get("scores") or {}
        if total is None:
            continue  # 缺分数数据不编造
        dim_scores = {k: _num(scores.get(k)) for k, _ in QUALITY_DIMS}
        points.append({
            "chapter_number": cn, "chapter_id": ch["_id"],
            "title": ch.get("title") or "", "total": total,
            "scores": dim_scores,
            "review_rounds": len(rounds),
            "round_totals": [t for t in (_num(r.get("total")) for r in rounds) if t is not None],
            "rework_count": int(stats.get("rework_count") or 0),
        })
    return points


def summarize_trend(points: list[dict], cfg: dict) -> dict:
    totals = [p["total"] for p in points]
    w = cfg["mean_window"]
    recent = totals[-w:] if totals else []
    prior = totals[-2 * w:-w] if len(totals) >= 2 * w else []
    recent_avg, prior_avg = _avg(recent), _avg(prior)
    dim_trends = {}
    for key, label in QUALITY_DIMS:
        vals = [(p["chapter_number"], p["scores"].get(key)) for p in points
                if p["scores"].get(key) is not None]
        series = [v for _, v in vals]
        dim_trends[key] = {
            "label": label,
            "latest": series[-1] if series else None,
            "decline_run": _decline_run(series),
            "recent_avg": _avg(series[-w:]),
            "prior_avg": _avg(series[-2 * w:-w]) if len(series) >= 2 * w else None,
            "delta_recent3": (round(_avg(series[-3:]) - _avg(series[-6:-3]), 2)
                              if len(series) >= 6 else None),
        }
    return {
        "points": points[-30:],
        "chapter_count": len(points),
        "latest_chapter": points[-1]["chapter_number"] if points else None,
        "latest_total": totals[-1] if totals else None,
        "recent_avg": recent_avg if len(recent) == w else _avg(recent),
        "recent_window": len(recent),
        "prior_avg": prior_avg,
        "mean_drop": (round(prior_avg - recent_avg, 2)
                      if prior_avg is not None and recent_avg is not None else None),
        "decline_run": _decline_run(totals),
        "dimension_trends": dim_trends,
    }


def detect_triggers(points: list[dict], cfg: dict) -> list[dict]:
    """纯函数触发判定。单章噪声（只跌一章）三种规则都不会命中。"""
    if not points:
        return []
    triggers = []
    totals = [p["total"] for p in points]
    need = cfg["decline_chapters"]
    run = _decline_run(totals)
    if run >= need:
        window = points[-run:]
        triggers.append({
            "type": "consecutive_decline", "label": f"连续{run}章总分下降",
            "from_chapter": window[0]["chapter_number"],
            "to_chapter": window[-1]["chapter_number"],
            "evidence": {"scores": [p["total"] for p in window], "decline_chapters": run},
        })
    w = cfg["mean_window"]
    if len(totals) >= 2 * w:
        recent_avg = _avg(totals[-w:])
        prior_avg = _avg(totals[-2 * w:-w])
        drop = round(prior_avg - recent_avg, 2)
        if drop >= cfg["mean_drop_threshold"]:
            triggers.append({
                "type": "mean_drop",
                "label": f"近{w}章均分较此前{w}章下降{drop}分",
                "from_chapter": points[-2 * w]["chapter_number"],
                "to_chapter": points[-1]["chapter_number"],
                "evidence": {"recent_avg": recent_avg, "prior_avg": prior_avg,
                             "drop": drop, "threshold": cfg["mean_drop_threshold"]},
            })
    for key in KEY_DIMS:
        vals = [(p["chapter_number"], p["scores"].get(key)) for p in points
                if p["scores"].get(key) is not None]
        series = [v for _, v in vals]
        drun = _decline_run(series)
        if drun >= need:
            window = vals[-drun:]
            triggers.append({
                "type": "dimension_decline", "dimension": key,
                "label": f"关键维度「{DIM_LABELS[key]}」连续{drun}章下降",
                "from_chapter": window[0][0], "to_chapter": window[-1][0],
                "evidence": {"scores": [v for _, v in window], "decline_chapters": drun},
            })
    return triggers


# ==================== 自动诊断 ====================
async def _diagnose(db: Database, project_id: str, points: list[dict],
                    trend: dict, next_chapter: int) -> dict:
    latest = points[-1]["chapter_number"]
    recent = points[-5:]
    # 掉分维度：近3章均分 vs 此前3章（不足6章用首尾差）
    dropping = []
    for key, label in QUALITY_DIMS:
        series = [p["scores"][key] for p in points if p["scores"].get(key) is not None]
        if len(series) >= 6:
            delta = round(_avg(series[-3:]) - _avg(series[-6:-3]), 2)
        elif len(series) >= 2:
            delta = round(series[-1] - series[0], 2)
        else:
            continue
        dropping.append({"dimension": key, "label": label, "delta": delta,
                         "latest": series[-1]})
    dropping.sort(key=lambda d: d["delta"])

    causes: list[dict] = []

    def cause(code, label, level, evidence, conclusion):
        causes.append({"code": code, "label": label, "level": level,
                       "evidence": evidence, "conclusion": conclusion})

    # 1) 重复剧情：近章相似度（复用 checks 原创性）+ 开头重复
    recent_chs = [c async for c in db.col("chapters").find(
        {"project_id": project_id, "status": {"$in": ARCHIVED_STATUSES},
         "chapter_number": {"$lte": latest}},
        {"chapter_number": 1, "title": 1, "content": 1, "shingle_hashes": 1})
        .sort("chapter_number", -1).limit(5)]
    recent_chs.sort(key=lambda c: c["chapter_number"])
    max_sim, sim_pair, dup_openings = 0.0, None, 0
    for i in range(1, len(recent_chs)):
        cur, prev = recent_chs[i], recent_chs[i - 1]
        sim = checks.originality_similarity(
            cur.get("content") or "",
            [{"chapter_id": prev["_id"], "chapter_number": prev["chapter_number"],
              "title": prev.get("title"), "shingle_hashes": prev.get("shingle_hashes"),
              "content": prev.get("content") or ""}],
            shingle_hashes(cur.get("content") or ""))
        if sim["max_score"] > max_sim:
            max_sim, sim_pair = sim["max_score"], [prev["chapter_number"], cur["chapter_number"]]
        dup_openings += len(checks.check_duplicate_opening(
            cur.get("content") or "", (prev.get("content") or "")[-900:],
            prev_opening=(prev.get("content") or "")[:900]))
    orig_max = 0.0
    async for oc in db.col("originality_checks").find(
            {"project_id": project_id,
             "chapter_number": {"$in": [p["chapter_number"] for p in recent]}},
            {"internal_similarity": 1}):
        orig_max = max(orig_max, float((oc.get("internal_similarity") or {}).get("max_score") or 0))
    max_sim = max(max_sim, orig_max)
    # 全书跨章情节重复（同事件/同骗局重演，含非相邻章如第14/56/57章）
    all_chs = [c async for c in db.col("chapters").find(
        {"project_id": project_id, "status": {"$in": ARCHIVED_STATUSES},
         "chapter_number": {"$lte": latest}},
        {"chapter_number": 1, "title": 1, "content": 1})
        .sort("chapter_number", 1).limit(300)]
    repeat_pairs = checks.plot_repeat_pairs(all_chs)
    dup_title_groups = checks.duplicate_title_groups(all_chs)
    if repeat_pairs:
        max_sim = max(max_sim, repeat_pairs[0]["similarity"])
        sim_pair = [repeat_pairs[0]["chapter_a"], repeat_pairs[0]["chapter_b"]]
    level = "主要可能" if max_sim >= 0.4 or dup_openings >= 2 \
        or dup_title_groups else \
        "可能" if max_sim >= 0.2 or dup_openings >= 1 else "未见明显"
    cause("repeat_plot", "剧情重复", level,
          {"max_similarity": round(max_sim, 3), "similar_pair": sim_pair,
           "duplicate_openings": dup_openings,
           "compared_chapters": len(all_chs),
           "plot_repeat_pairs": repeat_pairs[:10],
           "duplicate_title_groups": [
               {"title": g["title"],
                "chapters": [c["chapter_number"] for c in g["chapters"]]}
               for g in dup_title_groups]},
          f"全书{len(all_chs)}章最高相似度{round(max_sim, 3)}"
          + (f"（第{sim_pair[0]}章与第{sim_pair[1]}章）" if sim_pair else "")
          + f"，开头重复信号{dup_openings}处"
          + ("；" + "；".join(p["note"] for p in repeat_pairs[:3])
             if repeat_pairs else "")
          + ("；重复标题：" + "、".join(
              f"《{g['title']}》第"
              + "/".join(str(c["chapter_number"]) for c in g["chapters"])
              + "章" for g in dup_title_groups) if dup_title_groups else "")
          + ("，剧情有重复堆叠迹象。" if level != "未见明显" else "，未见明显重复。"))

    # 2) 记忆污染：上下文事实量
    bible = await db.col("story_bibles").find_one({"project_id": project_id}) or {}
    bible_facts = len(bible.get("facts") or []) + len(bible.get("fact_records") or [])
    mem_facts, mem_count = 0, 0
    async for m in db.col("story_memories").find(
            {"project_id": project_id}, {"facts": 1}).sort("chapter_number", -1).limit(8):
        mem_count += 1
        mem_facts += len(m.get("facts") or [])
    unresolved = len(bible.get("unresolved_conflicts") or [])
    characters = await db.col("characters").count_documents({"project_id": project_id})
    fact_total = bible_facts + mem_facts
    level = "主要可能" if fact_total >= 200 or unresolved >= 20 else \
        "可能" if fact_total >= 100 or unresolved >= 10 else "未见明显"
    cause("memory_pollution", "上下文堆脏", level,
          {"bible_facts": bible_facts, "recent_memory_facts": mem_facts,
           "memory_chapters": mem_count, "unresolved_conflicts": unresolved,
           "characters": characters},
          f"故事圣经事实{bible_facts}条、近{mem_count}章记忆事实{mem_facts}条、"
          f"未解决冲突{unresolved}条、人物{characters}个"
          + ("，上下文事实量偏大，易挤占本章冲突与细节。" if level != "未见明显"
             else "，事实量尚在可控范围。"))

    # 3) 伏笔积压
    open_fs = [f async for f in db.col("foreshadows").find(
        {"project_id": project_id, "status": {"$ne": "resolved"}})]
    overdue, due_soon, oldest_age = [], [], 0
    for f in open_fs:
        planted, planned = f.get("planted_chapter"), f.get("planned_payoff_chapter")
        age = latest - planted if isinstance(planted, int) else 0
        oldest_age = max(oldest_age, age)
        if (isinstance(planned, int) and latest > planned) or age > 50:
            overdue.append(f)
        elif (isinstance(planned, int) and planned - latest <= 3) or age >= 20:
            due_soon.append(f)
    level = "主要可能" if len(overdue) >= 3 else \
        "可能" if overdue or len(due_soon) >= 3 else "未见明显"
    cause("foreshadow_backlog", "伏笔积压未回收", level,
          {"open": len(open_fs), "overdue": len(overdue), "due_soon": len(due_soon),
           "oldest_age_chapters": oldest_age,
           "overdue_titles": [f.get("title") for f in overdue[:3]],
           "due_titles": [f.get("title") for f in (overdue + due_soon)[:5]]},
          f"未回收伏笔{len(open_fs)}条，其中超期{len(overdue)}条、临近到期{len(due_soon)}条、"
          f"最久已埋{oldest_age}章"
          + ("，积压会拖慢推进感。" if level != "未见明显" else "，暂无明显积压。"))

    # 4) 章节计划冲突弱（下一章 + 近章计划）
    plans = [p async for p in db.col("chapter_plans").find(
        {"project_id": project_id,
         "chapter_number": {"$gte": latest - 2, "$lte": next_chapter}})
        .sort("chapter_number", 1)]
    weak_plans, hook_missing, key_events_total = 0, 0, 0
    for p in plans:
        scenes = p.get("scenes") or []
        conflicts = [str(s.get("conflict") or "") for s in scenes if isinstance(s, dict)]
        key_events_total += len(p.get("key_events") or [])
        if not str(p.get("ending_hook") or "").strip():
            hook_missing += 1
        if not conflicts or sum(len(c) for c in conflicts) < 20 \
                or len(p.get("key_events") or []) < 2:
            weak_plans += 1
    level = "主要可能" if plans and weak_plans >= max(2, len(plans) - 1) else \
        "可能" if weak_plans or hook_missing else "未见明显"
    cause("weak_plan", "章节计划冲突弱", level,
          {"plans_checked": len(plans), "weak_plans": weak_plans,
           "missing_ending_hook": hook_missing, "key_events_total": key_events_total},
          f"核查{len(plans)}章计划，其中冲突/关键事件偏弱{weak_plans}章、"
          f"缺结尾钩子{hook_missing}章"
          + ("，计划后劲不足易写成流水账。" if level != "未见明显" else "，计划冲突尚可。"))

    # 5) 返工过拟合：返工后阅读吸引力下降
    read_deltas, total_deltas, rework_chapters = [], [], 0
    for p in recent:
        rounds = [r async for r in db.col("reviews").find(
            {"project_id": project_id, "chapter_number": p["chapter_number"],
             "source": "llm+deterministic", "total": {"$gt": 0}}).sort("created_at", 1)]
        if len(rounds) >= 2:
            rework_chapters += 1
            first_r = _num((rounds[0].get("scores") or {}).get("readability"))
            last_r = _num((rounds[-1].get("scores") or {}).get("readability"))
            if first_r is not None and last_r is not None:
                read_deltas.append(round(last_r - first_r, 1))
            total_deltas.append(round(float(rounds[-1]["total"]) - float(rounds[0]["total"]), 1))
    avg_read_delta = _avg(read_deltas)
    dropped = sum(1 for d in read_deltas if d < 0)
    level = "主要可能" if avg_read_delta is not None and avg_read_delta <= -3 else \
        "可能" if dropped >= 2 or (avg_read_delta is not None and avg_read_delta < 0) \
        else "未见明显"
    cause("rework_overfit", "返工过拟合审稿", level,
          {"reworked_chapters": rework_chapters,
           "readability_deltas": read_deltas, "avg_readability_delta": avg_read_delta,
           "total_deltas": total_deltas},
          f"近{len(recent)}章中{rework_chapters}章多轮返工，返工后阅读吸引力平均变化"
          f"{avg_read_delta if avg_read_delta is not None else '无数据'}分"
          + ("，有为过审牺牲吸引力的迹象。" if level != "未见明显" else "，未见明显过拟合。"))

    # 6) 审稿漂移：同章多轮分数方差
    stds = [round(statistics.pstdev(p["round_totals"]), 2)
            for p in recent if len(p["round_totals"]) >= 2]
    max_std, avg_std = (max(stds) if stds else 0.0), (_avg(stds) or 0.0)
    level = "主要可能" if max_std >= 5 else "可能" if max_std >= 3 else "未见明显"
    cause("review_drift", "审稿尺度漂移", level,
          {"chapters_with_rounds": len(stds), "max_std": max_std, "avg_std": avg_std,
           "round_totals": {str(p["chapter_number"]): p["round_totals"] for p in recent}},
          f"同章多轮总分标准差最高{max_std}分、平均{avg_std}分"
          + ("，审稿尺度波动较大，趋势判断需结合维度看。" if level != "未见明显"
             else "，审稿尺度相对稳定。"))

    # 7) 真实读者掉点（数据闭环回填，无数据不编造）
    try:
        from .feedback import collect_records, completion_drop_hint
        hint = completion_drop_hint(await collect_records(db), project_id)
    except Exception:  # noqa: BLE001 闭环数据异常不打死守卫
        hint = None
    if hint:
        causes.append(hint)

    rank = {"主要可能": 0, "可能": 1, "未见明显": 2}
    causes.sort(key=lambda c: rank[c["level"]])
    top = [c for c in causes if c["level"] != "未见明显"][:3]
    worst_dims = [d for d in dropping if d["delta"] < 0][:3]
    conclusion = (
        "掉分维度：" + ("、".join(f"{d['label']}{d['delta']:+}分" for d in worst_dims)
                       if worst_dims else "各维度未见集中下滑")
        + "。可能原因：" + ("；".join(c["conclusion"] for c in top)
                            if top else "各项核查未见明显异常，可能是剧情阶段性平缓或审稿噪声。"))
    return {"dropping_dimensions": dropping, "causes": causes, "conclusion": conclusion}


# ==================== 策略 ====================
def _strategy_actions(level: int, diagnosis: dict, cfg: dict) -> list[dict]:
    due = []
    for c in diagnosis.get("causes") or []:
        if c["code"] == "foreshadow_backlog":
            due = c["evidence"].get("due_titles") or []
    actions = [
        {"code": "context_compression", "label": "上下文压缩只留关键事实",
         "detail": "生产提示只保留关键事实、本章人物与上一章结尾，普通事实/事件/剧情弧不再堆入"
                   + ("；升级后压缩更严" if level >= 2 else "")},
        {"code": "plan_conflict_hook", "label": "强化本章计划冲突与钩子",
         "detail": "每场必须有明确冲突与结果，开篇抛问题、章末留钩子，禁止流水账过渡"},
        {"code": "style_anchor", "label": "注入高分章节风格锚点",
         "detail": "参考近期高分章的节奏与文风，只学风格不抄剧情"},
        {"code": "foreshadow_payoff", "label": "提前回收到期伏笔",
         "detail": ("优先推进/回收：" + "、".join(str(t) for t in due if t)) if due
                   else "无到期伏笔时推进一条未回收伏笔"},
        {"code": "rework_guard", "label": "返工选优防越改越差",
         "detail": "返工保留阅读吸引力与情节推进，选优兼顾关键维度，不为过审磨平文风"},
    ]
    if level >= 2:
        actions.append({"code": "plan_refresh", "label": "计划刷新（升级）",
                        "detail": "重构本章场景顺序与冲突升级路径，加入反转或代价，删无推进场景"})
    actions.append({
        "code": "backup_model", "label": "换备用模型写一章",
        "detail": "已开启：下一章正文草稿改用备用模型" if cfg["switch_backup_model"]
                  else "未开启（默认关，可在设置页开启）"})
    return actions


def _directive(level: int, diagnosis: dict, anchor: dict | None) -> str:
    lines = [f"【分数趋势守卫·策略等级{level}】近期分数连降，本章按以下策略生产，"
             "不得停滞等待人工：",
             "1. 上下文已压缩：只依据关键事实与本章人物状态写，不要复述前文信息；",
             "2. 强化冲突与钩子：开篇300字内抛问题，每场有冲突与结果，章末留明确钩子；"
             "推进主线或人物关系，禁止重复近章桥段与开头方式；"]
    due = []
    for c in diagnosis.get("causes") or []:
        if c["code"] == "foreshadow_backlog":
            due = [t for t in (c["evidence"].get("due_titles") or []) if t]
    lines.append("3. 伏笔：" + (f"优先推进或回收到期伏笔「{'、'.join(str(t) for t in due[:3])}」；"
                               if due else "推进一条未回收伏笔；"))
    if anchor and anchor.get("excerpt"):
        lines.append(f"4. 风格锚点（第{anchor['chapter_number']}章，{anchor['total']}分，"
                     f"只学节奏文风、禁止照抄剧情）：\n{anchor['excerpt']}")
    lines.append("5. 返工时保留阅读吸引力与情节推进，不为迎合审稿 minor 建议磨平文风、"
                 "删掉冲突或把正文改成梗概。")
    if level >= 2:
        lines.append("6. 升级策略：重构场景顺序，冲突逐场升级并付出代价，加入一次反转或"
                     "信息揭晓；删掉一切无推进的过渡场景。")
    if level >= 3:
        lines.append("7. 强升级：本章必须回收或实质推进一条到期伏笔，并让主角做出"
                     "不可逆选择，章末钩子直接指向下一章危机。")
    return "\n".join(lines)


async def _style_anchor(db: Database, project_id: str, points: list[dict]) -> dict | None:
    if not points:
        return None
    best = max(points[-15:], key=lambda p: p["total"])
    ch = await db.col("chapters").find_one({"_id": best["chapter_id"]}, {"content": 1})
    content = (ch or {}).get("content") or ""
    if not content:
        return None
    # 取中段片段作风格锚点，避开开头钩子与结尾悬念的具体剧情
    start = max(0, len(content) // 3)
    excerpt = content[start:start + 600].strip()
    return {"chapter_number": best["chapter_number"], "title": best["title"],
            "total": best["total"], "excerpt": excerpt}


async def _backup_model(db: Database, settings: dict) -> dict | None:
    models = [m async for m in db.col("model_configs").find(
        {"enabled": True, "role": "backup"}).sort("priority", 1)]
    default_id = settings.get("default_model_id")
    draft_assign = (settings.get("model_assignments") or {}).get("chapter_draft")
    for m in models:
        if m["_id"] not in (default_id, draft_assign):
            return {"model_id": m["_id"], "model_name": m.get("name"),
                    "model": m.get("model_name")}
    return None


# ==================== 评估 / 观察 / 应用 ====================
async def _active_event(db: Database, project_id: str) -> dict | None:
    return await db.col("score_guard_events").find_one(
        {"project_id": project_id, "status": "observing"},
        sort=[("created_at", -1)])


async def evaluate_score_guard(db: Database, project_id: str,
                               upto_chapter: int | None = None,
                               task_id: str | None = None) -> dict:
    """评估趋势：触发建诊断 / 观察期更新 / 回升解除 / 未回升升级。幂等。"""
    settings = await db.get_settings()
    cfg = guard_settings(settings)
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        # 短故事 id 不在长篇 projects 中：守卫不适用，绝不误触发
        return {"enabled": cfg["enabled"], "applicable": False,
                "reason": "非长篇项目（短故事单篇不适用）", "event": None,
                "trend": summarize_trend([], cfg), "action": "skipped"}
    points = await collect_score_points(db, project_id, upto_chapter)
    trend = summarize_trend(points, cfg)
    if not cfg["enabled"]:
        return {"enabled": False, "applicable": True, "event": None,
                "trend": trend, "action": "disabled"}
    if not points:
        return {"enabled": True, "applicable": True, "event": None,
                "trend": trend, "action": "no_data"}

    active = await _active_event(db, project_id)
    if active:
        return await _observe(db, active, points, trend, cfg, task_id)

    triggers = detect_triggers(points, cfg)
    if not triggers:
        return {"enabled": True, "applicable": True, "event": None,
                "trend": trend, "action": "normal"}
    latest = points[-1]["chapter_number"]
    # 刚解除后 2 章内仅均分规则不重复触发（分数回升但均分窗口未消化）
    last_resolved = await db.col("score_guard_events").find_one(
        {"project_id": project_id, "status": "resolved"}, sort=[("resolved_at", -1)])
    if last_resolved and all(t["type"] == "mean_drop" for t in triggers) \
            and latest - int(last_resolved.get("resolved_chapter") or 0) <= 2:
        return {"enabled": True, "applicable": True, "event": None,
                "trend": trend, "action": "cooldown"}
    from_chapter = min(t["from_chapter"] for t in triggers)
    trigger_key = f"{from_chapter}-{latest}"
    existing = await db.col("score_guard_events").find_one(
        {"project_id": project_id, "trigger_key": trigger_key})
    if existing:
        return {"enabled": True, "applicable": True, "event": existing,
                "trend": trend, "action": "already_recorded"}
    diagnosis = await _diagnose(db, project_id, points, trend, latest + 1)
    anchor = await _style_anchor(db, project_id, points)
    baseline = trend["recent_avg"] if trend["recent_window"] == cfg["mean_window"] \
        else _avg([p["total"] for p in points[-3:]])
    event = {
        "_id": new_id("guard_"), "project_id": project_id,
        "trigger_key": trigger_key, "status": "observing", "level": 1,
        "trigger_chapter": latest,
        "trigger_window": {"from_chapter": from_chapter, "to_chapter": latest},
        "triggers": triggers, "baseline_avg": baseline,
        "baseline_latest": points[-1]["total"],
        "trend_snapshot": {k: trend[k] for k in
                           ("recent_avg", "prior_avg", "mean_drop", "decline_run",
                            "dimension_trends")},
        "diagnosis": diagnosis,
        "strategy": {
            "level": 1, "actions": _strategy_actions(1, diagnosis, cfg),
            "directive": _directive(1, diagnosis, anchor), "anchor": anchor,
            "backup_model": {"enabled": cfg["switch_backup_model"],
                             "used_chapter": None, "model_id": None, "model_name": None},
            "applications": [], "applied_chapters": [],
        },
        "observation": {"required": cfg["observation_chapters"], "chapters": [],
                        "result": "pending", "start_chapter": latest},
        "history": [{"at": now(), "action": "triggered",
                     "detail": "；".join(t["label"] for t in triggers)}],
        "version": 1, "created_at": now(), "updated_at": now(),
    }
    try:
        await db.col("score_guard_events").insert_one(event)
    except DuplicateKeyError:
        # 触发键或活跃唯一索引冲突：复用胜者事件（活跃优先）
        existing = await _active_event(db, project_id) or \
            await db.col("score_guard_events").find_one(
                {"project_id": project_id, "trigger_key": trigger_key})
        return {"enabled": True, "applicable": True, "event": existing,
                "trend": trend, "action": "already_recorded"}
    await db.log("score_guard",
                 f"分数趋势守卫触发（第{latest}章）："
                 + "；".join(t["label"] for t in triggers)
                 + "。已自动诊断，下一章切换生产策略。",
                 level="WARNING", project_id=project_id, task_id=task_id,
                 event_id=event["_id"])
    return {"enabled": True, "applicable": True, "event": event,
            "trend": trend, "action": "triggered"}


async def _observe(db: Database, event: dict, points: list[dict], trend: dict,
                   cfg: dict, task_id: str | None) -> dict:
    obs = event.get("observation") or {}
    start = int(obs.get("start_chapter") or event["trigger_chapter"])
    applied = set((event.get("strategy") or {}).get("applied_chapters") or [])
    observed = [p for p in points if p["chapter_number"] > start
                and (not applied or p["chapter_number"] in applied)]
    required = int(obs.get("required") or cfg["observation_chapters"])
    obs_chapters = [{"chapter_number": p["chapter_number"], "total": p["total"]}
                    for p in observed]
    if len(observed) < required:
        if obs_chapters != obs.get("chapters"):
            await db.col("score_guard_events").update_one(
                {"_id": event["_id"], "status": "observing",
                 "version": event.get("version", 1)},
                {"$set": {"observation.chapters": obs_chapters,
                          "observation.result": "pending", "updated_at": now()},
                 "$inc": {"version": 1}})
            event = await db.col("score_guard_events").find_one({"_id": event["_id"]})
        return {"enabled": True, "applicable": True, "event": event,
                "trend": trend, "action": "observing"}

    window = observed[:required]
    obs_avg = _avg([p["total"] for p in window])
    baseline = event.get("baseline_avg")
    trigger_types = {t["type"] for t in event.get("triggers") or []}
    # 连降中断：观察窗内出现不降的一章，且末章不低于观察首章
    decline_broken = any(window[i]["total"] >= window[i - 1]["total"]
                         for i in range(1, len(window))) \
        and window[-1]["total"] >= window[0]["total"]
    recovered = (baseline is not None and obs_avg is not None and obs_avg > baseline) \
        or ("consecutive_decline" in trigger_types and decline_broken
            and window[-1]["total"] > event.get("baseline_latest", 0))
    last_chapter = window[-1]["chapter_number"]
    if recovered:
        _rr = await db.col("score_guard_events").update_one(
            {"_id": event["_id"], "status": "observing",
             "version": event.get("version", 1)},
            {"$set": {"status": "resolved", "resolved_at": now(),
                      "resolved_chapter": last_chapter,
                      "observation.chapters": obs_chapters,
                      "observation.result": "resolved",
                      "observation.avg": obs_avg, "updated_at": now()},
             "$push": {"history": {"at": now(), "action": "resolved",
                                   "detail": f"观察{required}章均分{obs_avg}，"
                                             f"高于触发时均分{baseline}或连降中断，守卫解除"}},
             "$inc": {"version": 1}})
        if _rr.matched_count == 0:
            event = await db.col("score_guard_events").find_one({"_id": event["_id"]})
            return {"enabled": True, "applicable": True, "event": event,
                    "trend": trend, "action": "observing"}
        await db.log("score_guard",
                     f"分数趋势守卫解除：观察章均分{obs_avg}（触发时均分{baseline}），"
                     "恢复常规生产策略。",
                     project_id=event["project_id"], task_id=task_id,
                     event_id=event["_id"])
        event = await db.col("score_guard_events").find_one({"_id": event["_id"]})
        return {"enabled": True, "applicable": True, "event": event,
                "trend": trend, "action": "resolved"}

    # 未回升：升级策略（上限3级），重置观察窗，不停链
    level = min(3, int(event.get("level") or 1) + 1)
    settings = await db.get_settings()
    diagnosis = event.get("diagnosis") or {}
    anchor = (event.get("strategy") or {}).get("anchor")
    strategy = {
        "level": level, "actions": _strategy_actions(level, diagnosis, cfg),
        "directive": _directive(level, diagnosis, anchor), "anchor": anchor,
        "backup_model": {"enabled": cfg["switch_backup_model"],
                         "used_chapter": None, "model_id": None, "model_name": None},
        "applications": (event.get("strategy") or {}).get("applications") or [],
        "applied_chapters": sorted(applied),
    }
    _er = await db.col("score_guard_events").update_one(
        {"_id": event["_id"], "status": "observing",
         "version": event.get("version", 1)},
        {"$set": {"level": level, "strategy": strategy, "baseline_avg": obs_avg,
                  "baseline_latest": window[-1]["total"],
                  "observation": {"required": required, "chapters": [],
                                  "result": "escalated", "start_chapter": last_chapter,
                                  "previous_avg": obs_avg},
                  "updated_at": now()},
         "$push": {"history": {"at": now(), "action": "escalated",
                               "detail": f"观察{required}章均分{obs_avg}未回升，"
                                         f"策略升级到等级{level}，继续生产不停链"}},
         "$inc": {"version": 1}})
    if _er.matched_count == 0:
        event = await db.col("score_guard_events").find_one({"_id": event["_id"]})
        return {"enabled": True, "applicable": True, "event": event,
                "trend": trend, "action": "observing"}
    await db.log("score_guard",
                 f"分数趋势守卫升级到等级{level}：观察均分{obs_avg}未回升，"
                 "已加强计划刷新与上下文压缩，继续生产。",
                 level="WARNING", project_id=event["project_id"], task_id=task_id,
                 event_id=event["_id"])
    event = await db.col("score_guard_events").find_one({"_id": event["_id"]})
    return {"enabled": True, "applicable": True, "event": event,
            "trend": trend, "action": "escalated"}


async def prepare_score_guard_for_chapter(db: Database, project_id: str,
                                          chapter_number: int,
                                          task_id: str | None = None) -> dict | None:
    """生产一章前调用：评估此前章节并把策略注入本章。幂等留痕。

    返回 ctx 注入用的守卫指令 dict；无守卫/关闭/短故事返回 None。
    """
    settings = await db.get_settings()
    cfg = guard_settings(settings)
    if not cfg["enabled"]:
        return None
    result = await evaluate_score_guard(db, project_id,
                                        upto_chapter=chapter_number - 1,
                                        task_id=task_id)
    event = result.get("event")
    if not event or event.get("status") != "observing":
        return None
    if chapter_number <= int(event.get("trigger_chapter") or 0):
        return None
    strategy = event.get("strategy") or {}
    level = int(event.get("level") or 1)
    applications = strategy.get("applications") or []
    already = any(a.get("chapter_number") == chapter_number
                  and a.get("level") == level for a in applications)
    backup = dict(strategy.get("backup_model") or {})
    backup_model_id = None
    if cfg["switch_backup_model"] and backup.get("used_chapter") in (None, chapter_number):
        found = await _backup_model(db, settings)
        if found:
            backup_model_id = found["model_id"]
            backup.update({"enabled": True, "used_chapter": chapter_number,
                           "model_id": found["model_id"],
                           "model_name": found["model_name"]})
    if not already:
        application = {
            "chapter_number": chapter_number, "level": level, "task_id": task_id,
            "applied_at": now(),
            "actions": [a["code"] for a in strategy.get("actions") or []],
            "backup_model_id": backup_model_id,
            "backup_model_name": backup.get("model_name") if backup_model_id else None,
        }
        applied = sorted(set(strategy.get("applied_chapters") or []) | {chapter_number})
        res = await db.col("score_guard_events").update_one(
            {"_id": event["_id"], "version": event.get("version", 1)},
            {"$set": {"strategy.applications": applications + [application],
                      "strategy.applied_chapters": applied,
                      "strategy.backup_model": backup, "updated_at": now()},
             "$push": {"history": {"at": now(), "action": "applied",
                                   "detail": f"第{chapter_number}章应用等级{level}策略"
                                             + (f"，正文改用备用模型{backup.get('model_name')}"
                                                if backup_model_id else "")}},
             "$inc": {"version": 1}})
        if res.matched_count:
            if task_id:
                task = await db.col("agent_tasks").find_one(
                    {"_id": task_id}, {"status": 1})
                await db.col("task_logs").insert_one({
                    "_id": new_id("tlog_"), "task_id": task_id,
                    "project_id": project_id,
                    "from_status": (task or {}).get("status"),
                    "to_status": (task or {}).get("status"),
                    "reason": f"分数趋势守卫：本章应用等级{level}策略"
                              "（上下文压缩/冲突钩子/风格锚点/伏笔回收/返工防过拟合"
                              + ("；正文改用备用模型" if backup_model_id else "") + "）",
                    "created_at": now()})
            await db.log("score_guard",
                         f"第{chapter_number}章已应用分数趋势守卫等级{level}策略。",
                         project_id=project_id, task_id=task_id,
                         event_id=event["_id"])
            # 计划留痕：守卫要求写入本章计划（注入计划，不只靠提示词）
            await db.col("chapter_plans").update_one(
                {"project_id": project_id, "chapter_number": chapter_number},
                {"$set": {"score_guard_notes": strategy.get("directive"),
                          "score_guard_level": level, "updated_at": now()}})
    else:
        # 已应用过（断点恢复）：备用模型只认当初记录的那一章
        rec = next((a for a in applications
                    if a.get("chapter_number") == chapter_number
                    and a.get("level") == level), {})
        backup_model_id = rec.get("backup_model_id")
    return {
        "event_id": event["_id"], "level": level,
        "directive": strategy.get("directive") or "",
        "actions": strategy.get("actions") or [],
        "anchor": strategy.get("anchor"),
        "backup_model_id": backup_model_id,
        "chapter_number": chapter_number,
    }


async def score_guard_overview(db: Database, project_id: str) -> dict:
    settings = await db.get_settings()
    cfg = guard_settings(settings)
    points = await collect_score_points(db, project_id)
    trend = summarize_trend(points, cfg)
    events = [e async for e in db.col("score_guard_events").find(
        {"project_id": project_id}).sort("created_at", -1).limit(5)]
    active = next((e for e in events if e.get("status") == "observing"), None)
    if not cfg["enabled"]:
        status = "disabled"
    elif active:
        status = "observing"
    elif not points:
        status = "no_data"
    else:
        status = "normal"
    return {
        "enabled": cfg["enabled"], "status": status,
        "status_cn": STATUS_CN[status],
        "settings": cfg,
        "trend": serialize(trend),
        "active_event": serialize(active) if active else None,
        "recent_events": serialize(events),
    }
