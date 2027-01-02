"""存量去模板化批量润色。

只针对诊断问题定向修改；结构/章首仅作可选建议（不强制轮换、
不逐章分配），与本章逻辑不合一律不用。润后重跑预检，目标就绪度
绿灯，未达标自动第二轮针对性润色（有界轮次 + 费用上限）。进度落
任务 checkpoint，可暂停/续跑，单章失败跳过不停批。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import re
import time
import zipfile

from . import checks, platform_precheck
from .agents import (compliance_review_agent, detemplate_agent,
                     originality_review_agent, quality_review_agent)
from .db import Database
from .attribution import attribution_from_result
from .llm import (BudgetExceeded, CallLimitExceeded, call_json,
                  resolve_chain)
from .production import LeaseLost, TaskCancelled, TaskPaused, _add_version, enqueue_task
from .publishing import publish_precheck
from .utils import count_cjk_words, format_publish_text, now

logger = logging.getLogger("novelfactory.detemplate")

SUGGESTED_VARIANTS = [
    {"name": "冲突现场切入", "structure": "开场即冲突现场，中段对手反扑，结尾代价落地",
     "payoff": "当场揭穿打脸"},
    {"name": "倒叙钩子", "structure": "先给结果一角，再倒回起因，结尾回到结果并推进一格",
     "payoff": "悬念揭露"},
    {"name": "对白推进", "structure": "以关键对白交锋推进，叙述只补动作与细节",
     "payoff": "谈判博弈占上风"},
    {"name": "误会错位", "structure": "信息错位制造误会，中段误会加深，结尾真相露头",
     "payoff": "误会解开的反转"},
    {"name": "险境脱困", "structure": "主角被逼入险境，靠细节与人情脱困，留新威胁",
     "payoff": "险胜脱困"},
    {"name": "日常经营", "structure": "日常场景里埋账目/人情细节，小事滚成大事",
     "payoff": "经营收获与口碑"},
    {"name": "代价抉择", "structure": "两难抉择贯穿全章，选一边付代价，结尾代价兑现",
     "payoff": "抉择后的情感兑现"},
    {"name": "证据链推进", "structure": "逐个证据出现、逐个被质疑，最后证据闭环",
     "payoff": "证据闭环定局"},
]
SUGGESTED_OPENINGS = [
    "冲突现场第一句出事", "一句对白开场", "具体数字/账目开场",
    "结果前置再倒叙", "人物小动作特写开场", "反常细节开场",
    "期限倒计时开场", "旁人议论切入",
]
SCOPES = ("all", "first3", "opening3", "first10", "unpublished")
MAX_ROUNDS_LIMIT = 3
# 单章硬超时：模型链重试/续写再长也不能无限卡住整批，超时跳过该章
CHAPTER_TIMEOUT_SECONDS = 600
PROGRESS_HEARTBEAT_SECONDS = 10
# 改动清单效果分级阈值（实证：多章 AI味只动 0~1.4 属噪声级，
# 第62章 22.6→27.6 明显变差）。有独立复审综合分时按综合分判，
# 否则按 AI味风险判；阈值内一律「无变化」，不冒充改善。
EFFECT_COMPOSITE_THRESHOLD = 2.0
EFFECT_AI_RISK_THRESHOLD = 1.5
EFFECT_GRADE_LABELS = {"improved": "明显改善", "unchanged": "无变化",
                       "worse": "变差", "unknown": "效果未知"}

# 每章每轮名义调用数：1 次改写 + 原稿三路复审 + 新稿三路复审
# + 1 次逐问题语义复审 = 8 次。整批预算必须按 >=8 次/章/轮重算
# 并覆盖全部调用（改写/三路复审/语义复审），否则默认单任务上限
# 60 次跑十几章就被复审调用截断、整批跑不完。
CALLS_PER_CHAPTER_ROUND = 8


def detemplate_call_budget(chapter_count: int, max_rounds: int) -> int:
    """整批调用预算：每章每轮 >=8 次 + 失败重试轮 8 次/章 +
    解析重试/续写余量。预算是防失控上限，不是预计消耗。"""
    n = max(1, int(chapter_count or 1))
    rounds = max(1, int(max_rounds or 1))
    return max(120, n * CALLS_PER_CHAPTER_ROUND * (rounds + 1) + 20)


def _validate_cost_cap(value) -> float:
    """cost_cap 校验：NaN/Infinity/负数/布尔一律拒绝。

    NaN 与任何数比较都为 False，旧写法 max(0.0, float(nan)) 会让
    费用上限静默失效（cost_cap > 0 恒假），必须显式拦截。
    """
    if isinstance(value, bool):
        raise ValueError("费用上限 cost_cap 必须是有限非负数")
    try:
        cap = float(value or 0)
    except (TypeError, ValueError):
        raise ValueError("费用上限 cost_cap 必须是有限非负数") from None
    if not math.isfinite(cap) or cap < 0:
        raise ValueError("费用上限 cost_cap 必须是有限非负数")
    return cap


async def _gather_cancel_orphans(coros) -> list:
    """gather 但任一失败/取消时取消其余在途任务，不留孤儿继续烧调用。"""
    tasks = [asyncio.create_task(c) for c in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def grade_polish_effect(ai_risk_before, ai_risk_after,
                        effect: dict | None) -> dict:
    """逐章润色效果分级：明显改善/无变化/变差/效果未知。

    delta 统一为正=变好。复审综合分优先（质量+原创+合规+AI味），
    历史批次无复审时用 AI味下降量。无数据不编造分级。
    """
    effect = effect or {}
    before_c, after_c = (effect.get("before_composite"),
                         effect.get("after_composite"))
    if before_c is not None and after_c is not None:
        delta = round(float(after_c) - float(before_c), 1)
        basis, threshold = "复审综合分", EFFECT_COMPOSITE_THRESHOLD
    elif ai_risk_before is not None and ai_risk_after is not None:
        delta = round(float(ai_risk_before) - float(ai_risk_after), 1)
        basis, threshold = "AI味风险", EFFECT_AI_RISK_THRESHOLD
    else:
        return {"effect_grade": "unknown",
                "effect_grade_label": EFFECT_GRADE_LABELS["unknown"],
                "effect_delta": None, "effect_basis": None,
                "export_recommended": False}
    grade = ("improved" if delta >= threshold
             else "worse" if delta <= -threshold else "unchanged")
    # 明显改善不凭综合分（第四轮复核）：major/critical 必须全部
    # semantically_resolved，signal_removed 只算待复审、不标改善；
    # minor 可凭 signal_removed 标确定性改善。保留原稿/待复审不标改善。
    if grade == "improved" and effect:
        states = effect.get("problem_states") or []
        if effect.get("decision") in ("keep_original",
                                      "pending_semantic_review"):
            grade = "unchanged"
        elif states:
            def _st(s):
                return s.get("status")
            def _sev(s):
                return s.get("severity") or "major"
            addressed = [s for s in states
                         if _st(s) == "semantically_resolved"
                         or (_sev(s) == "minor"
                             and _st(s) == "signal_removed")]
            blocked = [s for s in states if _st(s) == "unresolved"
                       or (_sev(s) in ("critical", "major")
                           and _st(s) != "semantically_resolved")]
            if blocked or not addressed:
                grade = "unchanged"
        else:
            # 历史批次无逐问题状态：旧 resolved 字段曾把信号消失
            # 算解决，不足以标明显改善，只保留分数变化供参考。
            grade = "unchanged"
    return {"effect_grade": grade,
            "effect_grade_label": EFFECT_GRADE_LABELS[grade],
            "effect_delta": delta, "effect_basis": basis,
            "export_recommended": grade == "improved"}


def select_scope(chapters: list[dict], scope: str) -> list[dict]:
    usable = [c for c in chapters if (c.get("content") or "").strip()]
    usable.sort(key=lambda c: c.get("chapter_number") or 0)
    if scope in ("first3", "opening3"):
        return usable[:3]
    if scope == "first10":
        return usable[:10]
    if scope == "unpublished":
        return [c for c in usable if c.get("status") != "PUBLISHED"]
    return usable  # all：全书全改（含已发布）


OPENING_FIX_ACTIONS = {
    "opening_hook": "第1章前500字先出事：把麻烦/损失/反常提前到第一段，"
                    "先冲突后背景",
    "protagonist_goal": "第1章给主角具体目标和期限（还多少钱、几天内、"
                        "拿不到会怎样）",
    "info_dump": "删开篇境界/势力/历史设定倾倒，只留与本章冲突直接"
                 "相关的信息",
}


def diagnose_chapters(chapters: list[dict],
                      readiness: dict | None = None,
                      opening_focus: bool = False) -> dict:
    """诊断→分类：逐章不合格分类（带原文证据），合格章不改。

    分类来源：语义诊断（梗概式/套话/对白缺席/抽象抒情）、AI味风险、
    章首雷同、结构骨架同构。无分类=合格，润色跳过并在报告中计数，
    不为改而改。opening_focus=True 时叠加开篇专项（钩子/目标/信息
    倾倒/冲突密度/章末钩子），前三章专项打磨用。
    """
    semantic = {d["chapter_number"]: d["findings"] for d in
                platform_precheck.semantic_diagnosis(chapters)}
    structure = platform_precheck.structure_similarity(chapters)
    opening_dup = {n for g in structure["opening_duplicates"]
                   for n in g["chapters"]}
    fingerprint = (readiness or {}).get("structure_fingerprint") or \
        platform_precheck.structure_fingerprint(chapters)
    dominant = fingerprint.get("dominant_skeleton")
    skeleton_ratio = fingerprint.get("same_structure_ratio") or 0
    skeleton_by_number = {r["chapter_number"]: r
                          for r in fingerprint.get("chapters") or []}
    out = {}
    for c in chapters:
        num = c.get("chapter_number")
        cats = [dict(f) for f in semantic.get(num, [])]
        risk = platform_precheck.analyze_ai_flavor(
            c.get("content") or "")["risk_score"]
        if risk >= 40 and not any(x["category"] == "套话堆叠" for x in cats):
            cats.append({"category": "AI味风险高",
                         "evidence": _opening_sample(c.get("content") or ""),
                         "interpretation": f"AI味风险 {risk} 分（文本风险指标）"})
        if num in opening_dup:
            cats.append({"category": "章首句式雷同",
                         "evidence": _opening_sample(c.get("content") or ""),
                         "interpretation": "章首句式与多章雷同，换切入方式"})
        row = skeleton_by_number.get(num) or {}
        if skeleton_ratio >= 0.4 and row.get("full_skeleton") == dominant:
            cats.append({"category": "结构骨架同构",
                         "evidence": _opening_sample(c.get("content") or ""),
                         "interpretation": f"完整骨架「{dominant}」同构率 "
                         f"{skeleton_ratio:.0%}，推进/解决方式与多章雷同"})
        for cat in cats:
            cat.setdefault("severity", CATEGORY_SEVERITY.get(
                str(cat.get("category") or "").split("·")[0], "major"))
        out[c["_id"]] = {"chapter_id": c["_id"], "chapter_number": num,
                         "qualified": not cats, "categories": cats,
                         "ai_risk": risk}
    if opening_focus and chapters:
        ordered = sorted(chapters,
                         key=lambda c: c.get("chapter_number") or 0)[:3]
        opening = platform_precheck.opening_check(ordered)
        by_number = {c.get("chapter_number"): c for c in ordered}
        # 开篇不强制统一结构：冲突密度/章末钩子单章缺失是参考信号，
        # 不进强制修改；三章全缺才判定为开篇问题。
        _items = opening.get("items") or []
        _conflict_all_fail = all(
            not i.get("ok") for i in _items
            if str(i.get("key", "")).startswith("conflict_ch"))
        _hook_all_fail = all(
            not i.get("ok") for i in _items
            if str(i.get("key", "")).startswith("end_hook_ch"))
        for item in _items:
            if item.get("ok"):
                continue
            _key = str(item.get("key") or "")
            if _key.startswith("conflict_ch") and not _conflict_all_fail:
                continue
            if _key.startswith("end_hook_ch") and not _hook_all_fail:
                continue
            key = item.get("key") or ""
            if key in OPENING_FIX_ACTIONS:
                target = ordered[0]
                action = OPENING_FIX_ACTIONS[key]
            elif key.startswith("conflict_ch"):
                target = by_number.get(int(key.removeprefix("conflict_ch")))
                action = "本章加一个有人反对主角、且有代价的事件，冲突前置"
            elif key.startswith("end_hook_ch"):
                target = by_number.get(int(key.removeprefix("end_hook_ch")))
                action = "章末留悬念/新麻烦，不要总结式收尾"
            else:
                continue
            if not target:
                continue
            entry = out[target["_id"]]
            entry["categories"].append({
                "category": f"开篇专项·{item.get('label')}",
                "severity": "major",
                "evidence": item.get("evidence") or "",
                "interpretation": action})
            entry["qualified"] = False
    return out


def _filter_chapter_ids(chapters: list[dict],
                        chapter_ids: list[str] | None) -> list[dict]:
    """chapter_ids 范围必须生效：给了名单只改名单内章（P0）。"""
    if not chapter_ids:
        return chapters
    wanted = set(chapter_ids)
    return [c for c in chapters if c["_id"] in wanted]


def _review_composite(review: dict, ai_risk: float) -> float:
    score = float(review.get("quality_total") or 0) - ai_risk * 0.2
    score -= {"低": 0, "中": 8, "高": 25}.get(
        review.get("originality_risk"), 8)
    if not review.get("compliance_passed"):
        score -= 50
    score -= 15 * int(review.get("critical_count") or 0)
    score -= 5 * int(review.get("major_count") or 0)
    return round(score, 1)


# 诊断问题默认严重度（诊断条目自带 severity 时以条目为准）。
# critical 须语义解决才可采用新稿；major 未解决/无法验证不标改善。
CATEGORY_SEVERITY = {
    "梗概式推进": "major", "套话堆叠": "major", "对白缺席": "major",
    "抽象抒情代替细节": "minor", "AI味风险高": "major",
    "章首句式雷同": "minor", "结构骨架同构": "major",
}
# 四状态（第三轮复核）：信号与语义严格区分，禁止等同。
# signal_removed=确定性信号消失，未经语义验证；
# semantically_resolved=复审/人工明确判定问题解决且信号不在；
# unresolved=信号或同类复审问题仍在；unverified=无法判定。
PROBLEM_STATUS_LABELS = {
    "signal_removed": "信号已消失（未语义验证）",
    "semantically_resolved": "语义已解决",
    "unresolved": "未解决", "unverified": "无法验证",
}

# 诊断分类 → 新稿是否仍触发的确定性判定。无法确定性判定的分类
# （开篇专项等）看复审 issues 是否仍报同类问题，不凭分数猜解决。
_CATEGORY_KEYWORDS = {
    "梗概式推进": ("梗概", "概括", "流水账", "展示"),
    "套话堆叠": ("套话", "模板", "AI味", "陈词"),
    "对白缺席": ("对白", "对话"),
    "抽象抒情代替细节": ("抽象", "抒情", "细节"),
    "AI味风险高": ("AI味", "模板", "套话"),
    "章首句式雷同": ("章首", "开头雷同", "开场"),
    "结构骨架同构": ("结构", "骨架", "同构", "模板"),
}


# resolved_diagnoses 输出协议（第四轮复核）：逐问题语义复审的结构化
# 输出。全仓核实（4162998）：此前只有 choose_better 消费端与测试夹具，
# 无任何生产者——复审 Agent 从不输出该字段，semantically_resolved
# 实际不可达。现由 _diagnosis_semantic_review（复用 quality_reviewer，
# 不新增 Agent）逐问题输出，结构校验不过一律不算语义解决（fail-closed）。
RESOLVED_DIAGNOSIS_STATUSES = ("semantically_resolved", "unresolved",
                               "unverified")
RESOLVED_CONFIDENCE_MIN = 0.6


def validate_resolved_diagnoses(raw, diagnosis: list[dict] | None,
                                before_text: str = "",
                                after_text: str = "") -> tuple[list[dict], list[str]]:
    """校验逐问题复审输出协议，返回 (有效条目, 校验错误)。

    每条须含 category/status/before_evidence/after_evidence/reasoning/
    confidence；category 须在诊断名单内且不重复；before_evidence 须逐字
    出自原稿（或诊断证据），after_evidence 须逐字出自新稿；reasoning
    非空；confidence 为 0-1 数值，判 semantically_resolved 须 >=0.6。
    纯字符串名单（旧夹具格式）不再构成语义解决证据。
    """
    errors: list[str] = []
    valid: list[dict] = []
    diagnosed = {str(d.get("category")): d for d in (diagnosis or [])
                 if d.get("category")}
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["resolved_diagnoses 不是数组"]
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        where = f"resolved_diagnoses[{i}]"
        if not isinstance(entry, dict):
            errors.append(f"{where} 不是对象（纯字符串不构成语义解决证据）")
            continue
        category = str(entry.get("category") or "")
        status = str(entry.get("status") or "")
        before_ev = str(entry.get("before_evidence") or "").strip()
        after_ev = str(entry.get("after_evidence") or "").strip()
        reasoning = str(entry.get("reasoning") or "").strip()
        confidence = entry.get("confidence")
        problems = []
        if category not in diagnosed:
            problems.append(f"category「{category}」不在诊断名单内")
        elif category in seen:
            problems.append(f"category「{category}」重复")
        if status not in RESOLVED_DIAGNOSIS_STATUSES:
            problems.append(f"status「{status}」不合法")
        diag_ev = str((diagnosed.get(category) or {}).get("evidence")
                      or "").strip()
        if not before_ev or (before_text and before_ev not in before_text
                             and before_ev != diag_ev):
            problems.append("before_evidence 未逐字出自原稿/诊断证据")
        if not after_ev or (after_text and after_ev not in after_text):
            problems.append("after_evidence 未逐字出自新稿")
        if not reasoning:
            problems.append("reasoning 为空")
        if isinstance(confidence, bool) or not isinstance(
                confidence, (int, float)) or not 0 <= float(confidence) <= 1:
            problems.append("confidence 不是 0-1 数值")
        elif status == "semantically_resolved" and float(
                confidence) < RESOLVED_CONFIDENCE_MIN:
            problems.append(
                f"confidence {confidence} 低于语义解决门槛 "
                f"{RESOLVED_CONFIDENCE_MIN}")
        if problems:
            errors.append(f"{where}（{category or '无分类'}）："
                          + "；".join(problems))
            continue
        seen.add(category)
        valid.append({"category": category, "status": status,
                      "before_evidence": before_ev,
                      "after_evidence": after_ev,
                      "reasoning": reasoning,
                      "confidence": float(confidence)})
    return valid, errors


def _problem_status(category: str, after_text: str, after_risk: float,
                    after: dict, verified: dict | None = None) -> str:
    """单问题四状态：信号与语义严格区分，禁止等同。

    - unresolved：确定性信号仍触发、复审仍报同类 major/critical，
      或逐问题复审明确判 unresolved。
    - semantically_resolved：逐问题复审按协议（证据逐字核对通过）
      明确判定解决，且确定性信号不在。
    - signal_removed：确定性信号消失，但无语义验证。
    - unverified：无确定性判定路径且无语义验证，不标已解决。
    """
    keywords = _CATEGORY_KEYWORDS.get(category.split("·")[0], ())
    issues = after.get("issues") or []
    if keywords and any(
            any(k in f"{i.get('type') or ''}{i.get('evidence') or ''}"
                f"{i.get('suggestion') or ''}" for k in keywords)
            and i.get("severity") in ("critical", "major")
            and i.get("evidence_verified") is not False
            for i in issues):
        return "unresolved"
    entry = (verified or {}).get(category)
    if entry and entry.get("status") == "unresolved":
        return "unresolved"
    signal_gone = None
    if after_text:
        semantic = platform_precheck.semantic_diagnosis(
            [{"chapter_number": 1, "content": after_text}])
        cats = {f["category"] for d in semantic for f in d["findings"]}
        if category in cats:
            return "unresolved"
        if category in ("梗概式推进", "套话堆叠", "对白缺席",
                        "抽象抒情代替细节"):
            signal_gone = True
        elif category == "AI味风险高":
            if after_risk >= 40:
                return "unresolved"
            signal_gone = True
    if entry and entry.get("status") == "semantically_resolved" \
            and signal_gone is not False:
        return "semantically_resolved"
    if entry and entry.get("status") == "unverified":
        return "unverified"
    if signal_gone:
        return "signal_removed"
    return "unverified"


# 新增严重问题/破坏因果人物：复审 issues 中出现原稿没有的
# critical/major，或因果/逻辑/人物/连续性类 major/critical，一律拒绝。
_CAUSAL_KEYWORDS = ("因果", "逻辑", "人物", "连续性", "前后矛盾", "设定冲突")


def choose_better(before: dict, after: dict, before_risk: float,
                  after_risk: float, diagnosis: list[dict] | None = None,
                  before_text: str = "", after_text: str = "") -> dict:
    """对比选优（第四轮复核：major 信号消失不算解决）。

    每问题独立四状态。正式采用须同时满足：原稿有诊断；修改针对
    诊断证据；major/critical 全部 semantically_resolved（仅
    signal_removed 进待复审、不覆盖原稿）；无 unresolved/unverified
    的 major/critical；minor 可凭 signal_removed 标确定性改善；
    不新增严重/合规问题、不破坏因果人物；综合分只作破坏性护栏。
    adoption_status: accepted / pending_semantic_review / keep_original，
    全程可追溯，不为测试降标准。
    """
    reasons: list[str] = []
    problems = [d for d in (diagnosis or []) if d.get("category")]
    diagnosed = [str(d["category"]) for d in problems]
    b = _review_composite(before, before_risk)
    a = _review_composite(after, after_risk)
    delta = round(a - b, 1)
    if not diagnosed:
        reasons.append("原稿无诊断问题，不为分数强行重写，保留原稿")
    if not after.get("compliance_passed"):
        reasons.append("润色稿合规复审未通过")
    if int(after.get("critical_count") or 0) > int(
            before.get("critical_count") or 0):
        reasons.append("润色稿新增 critical 问题")
    if int(after.get("major_count") or 0) > int(
            before.get("major_count") or 0):
        reasons.append("润色稿新增 major 问题")
    _risk_rank = {"低": 0, "中": 1, "高": 2}
    if _risk_rank.get(after.get("originality_risk"), 1) > _risk_rank.get(
            before.get("originality_risk"), 1):
        reasons.append("润色稿内部原创性风险上升")
    before_issue_keys = {
        (str(i.get("type") or ""), str(i.get("severity") or ""))
        for i in (before.get("issues") or [])}
    for i in after.get("issues") or []:
        if i.get("severity") not in ("critical", "major"):
            continue
        if i.get("evidence_verified") is False:
            continue  # 证据验真失败不作拒绝依据（防编造证据误杀）
        blob = f"{i.get('type') or ''}{i.get('evidence') or ''}"
        if any(k in blob for k in _CAUSAL_KEYWORDS) and (
                str(i.get("type") or ""), str(i.get("severity"))) \
                not in before_issue_keys:
            reasons.append("润色稿新增因果/人物/连续性严重问题："
                           + str(i.get("type") or "逻辑"))
            break
    targeted = None
    if before_text and after_text:
        if before_text.strip() == after_text.strip():
            targeted = False
            reasons.append("润色稿与原稿无实质改动")
        else:
            # targeted 只对套话/梗概：这两类证据是问题句本身，保留即
            # 未针对。其余分类（AI味/结构同构/章首雷同/开篇专项等）
            # 证据多为章首样本句，保留首句不等于没改，不得误拒。
            targeted_problems = [
                d for d in problems
                if str(d.get("category") or "").split("·")[0]
                in ("套话堆叠", "梗概式推进")]
            evidences = [str(d.get("evidence") or "").strip()
                         for d in targeted_problems]
            evidences = [e for e in evidences if len(e) >= 8]
            if evidences:
                untouched = [d["category"] for d in targeted_problems
                             if len(str(d.get("evidence") or "").strip()) >= 8
                             and str(d.get("evidence") or "").strip()
                             in after_text]
                targeted = not untouched
                if untouched:
                    reasons.append("诊断证据句未被改动（未针对）："
                                   + "、".join(map(str, untouched)))
            else:
                targeted = True
    verified_entries, validation_errors = validate_resolved_diagnoses(
        after.get("resolved_diagnoses"), problems, before_text, after_text)
    verified = {e["category"]: e for e in verified_entries}
    states = []
    for d in problems:
        category = str(d["category"])
        severity = str(d.get("severity") or CATEGORY_SEVERITY.get(
            category.split("·")[0], "major"))
        status = _problem_status(category, after_text, after_risk, after,
                                 verified)
        entry = verified.get(category) or {}
        states.append({"category": category, "severity": severity,
                       "status": status,
                       "status_label": PROBLEM_STATUS_LABELS[status],
                       "before_evidence": entry.get("before_evidence")
                       or str(d.get("evidence") or ""),
                       "after_evidence": entry.get("after_evidence") or "",
                       "reasoning": entry.get("reasoning") or "",
                       "confidence": entry.get("confidence")})
    resolved = [s["category"] for s in states
                if s["status"] == "semantically_resolved"]
    signal_removed = [s["category"] for s in states
                      if s["status"] == "signal_removed"]
    unresolved = [s["category"] for s in states
                  if s["status"] == "unresolved"]
    unverifiable = [s["category"] for s in states
                    if s["status"] == "unverified"]
    if unresolved:
        reasons.append("诊断问题未解决：" + "、".join(unresolved))
    # major/critical 仅 signal_removed：待语义复审，不正式采用、
    # 不覆盖原稿（与 unresolved/新增问题等硬拒绝区分，可追溯）
    pending = [s["category"] for s in states
               if s["severity"] in ("critical", "major")
               and s["status"] == "signal_removed"]
    pending_reasons = []
    if pending:
        pending_reasons.append(
            "major/critical 仅信号消失、未经语义复审，进待复审不覆盖"
            "原稿：" + "、".join(pending))
    major_unverified = [s["category"] for s in states
                        if s["status"] == "unverified"
                        and s["severity"] in ("critical", "major")]
    if major_unverified:
        reasons.append("major/critical 问题无法验证，不标已解决、保留原稿："
                       + "、".join(major_unverified))
    deterministic = [s["category"] for s in states
                     if s["severity"] == "minor"
                     and s["status"] == "signal_removed"]
    addressed = resolved + deterministic
    if diagnosed and not addressed and not pending:
        reasons.append("无任一诊断问题语义解决或 minor 确定性改善，保留原稿")
    if delta <= -EFFECT_COMPOSITE_THRESHOLD:
        reasons.append(f"综合分 {b}→{a} 明显下降，疑似破坏原稿，保留原稿")
    accept = not reasons and not pending_reasons
    adoption_status = ("accepted" if accept
                       else "pending_semantic_review"
                       if pending and not reasons else "keep_original")
    substantive = bool(accept and addressed and not unresolved
                       and not major_unverified and not pending)
    return {"accept": accept, "adoption_status": adoption_status,
            "pending_semantic_review": adoption_status
            == "pending_semantic_review",
            "pending_categories": pending,
            "deterministic_improvement_categories": deterministic,
            "resolved_diagnoses": verified_entries,
            "resolved_validation_errors": validation_errors,
            "before_composite": b,
            "after_composite": a, "composite_delta": delta,
            "diagnosed_categories": diagnosed,
            "problem_states": states,
            "resolved_categories": resolved,
            "signal_removed_categories": signal_removed,
            "unresolved_categories": unresolved,
            "unverifiable_categories": unverifiable,
            "targeted": targeted,
            "substantive_improvement": substantive,
            "reasons": reasons + pending_reasons or [
                "逐问题状态：" + "；".join(
                    f"{s['category']}={s['status_label']}" for s in states)
                + f"；综合分 {b}→{a}（仅护栏，非采用依据），"
                "无新增严重/合规/因果人物问题"]}


def _review_summary(q: dict, o: dict, c: dict) -> dict:
    issues = (q.get("issues") or []) + (o.get("issues") or []) \
        + (c.get("violations") or [])
    # 计数只算证据验真通过（或未标注）的条目：evidence_verified=False
    # 是模型编造/对不上原文的证据，计数会误杀润色稿（与生产管线
    # _evidenced 口径一致）；条目本身保留在 issues 里留痕。
    evidenced = [i for i in issues
                 if i.get("evidence_verified") is not False]
    compliance_passed = bool(c.get("passed"))
    if not compliance_passed and c.get("risk_level") != "高" and not any(
            v.get("severity") in ("critical", "major")
            and v.get("evidence_verified") is not False
            for v in (c.get("violations") or [])):
        # 合规未通过仅由证据验真失败的 critical/major 触发时不误杀
        compliance_passed = True
    return {"quality_scores": q.get("scores") or {},
            "quality_total": q.get("llm_total"),
            "quality_summary": q.get("summary") or "",
            "originality_risk": o.get("risk_level"),
            "originality_summary": o.get("summary") or "",
            "compliance_passed": compliance_passed,
            "compliance_risk": c.get("risk_level"),
            "compliance_summary": c.get("summary") or "",
            "critical_count": sum(1 for i in evidenced
                                  if i.get("severity") == "critical"),
            "major_count": sum(1 for i in evidenced
                               if i.get("severity") == "major"),
            "issues": [{"type": i.get("type"), "severity": i.get("severity"),
                        "evidence": str(i.get("evidence") or "")[:160],
                        "evidence_verified": i.get("evidence_verified"),
                        "suggestion": str(i.get("suggestion") or "")[:160]}
                       for i in issues[:12]]}


def diagnosis_review_prompt(diagnosis: list[dict], before_text: str,
                            after_text: str) -> tuple[str, str]:
    """逐问题语义复审提示词（复用 quality_reviewer，不新增 Agent）。

    每个诊断问题单独判定，输出协议与 validate_resolved_diagnoses 对齐；
    信号词消失不等于问题解决，必须看语义是否真改。
    """
    system = (
        "【任务:quality_review】你是独立审稿人，逐条复审润色稿是否真"
        "解决了原稿的诊断问题。"
        "只输出合法 JSON，不要 Markdown 围栏。判定标准：问题在语义上"
        "消失才算 semantically_resolved；只是换词、删信号词但同类问题"
        "仍在，判 unresolved；证据不足判 unverified。不得因为分数或"
        "措辞变顺就判解决。before_evidence 必须逐字引用原稿，"
        "after_evidence 必须逐字引用润色稿对应位置。")
    items = "\n".join(
        f"- category={d.get('category')} severity="
        f"{d.get('severity') or 'major'} 诊断证据：「"
        f"{d.get('evidence') or ''}」 说明：{d.get('interpretation') or ''}"
        for d in diagnosis if d.get("category"))
    user = (
        f"【待复审诊断问题（逐条判定，不得遗漏或新增 category）】\n{items}\n"
        f"【原稿】\n{before_text[:9000]}\n【润色稿】\n{after_text[:9000]}\n"
        "严格输出 JSON：{\"resolved_diagnoses\":[{\"category\":str,"
        "\"status\":\"semantically_resolved|unresolved|unverified\","
        "\"before_evidence\":\"逐字引用原稿\","
        "\"after_evidence\":\"逐字引用润色稿\","
        "\"reasoning\":\"判定理由\",\"confidence\":0-1数字}]}")
    return system, user


async def _diagnosis_semantic_review(db: Database, *, project_id: str,
                                     task_id: str, diagnosis: list[dict],
                                     before_text: str,
                                     after_text: str,
                                     call_limit_override: int | None = None) -> dict:
    """逐问题语义复审生产者：resolved_diagnoses 的唯一来源。

    输出经结构校验（证据逐字核对）；校验失败带错误重试一次，仍失败
    返回空名单+错误记录，选优按待复审/保留原稿处理（fail-closed）。
    """
    problems = [d for d in (diagnosis or []) if d.get("category")]
    if not problems:
        return {"resolved_diagnoses": [], "validation_errors": [],
                "model_attribution": None}
    system, user = diagnosis_review_prompt(problems, before_text, after_text)
    errors: list[str] = []
    for attempt in range(2):
        try:
            res = await call_json(
                db, task_type="quality_review", agent="quality_reviewer",
                system=system, user=user, project_id=project_id,
                task_id=task_id, temperature=0.1, max_tokens=4000,
                call_limit_override=call_limit_override)
        except (BudgetExceeded, CallLimitExceeded):
            raise  # 预算类异常上抛停批，绝不吞成待复审继续烧下一章
        except Exception as e:  # 模型不可用：如实记录，不编造语义解决
            return {"resolved_diagnoses": [],
                    "validation_errors": [f"逐问题复审调用失败：{e}"],
                    "model_attribution": None}
        parsed = res.get("parsed") if isinstance(res, dict) else None
        raw = parsed.get("resolved_diagnoses")             if isinstance(parsed, dict) else None
        valid, errors = validate_resolved_diagnoses(
            raw, problems, before_text, after_text)
        covered = {e["category"] for e in valid}
        missing = [str(d["category"]) for d in problems
                   if str(d["category"]) not in covered]
        if valid and not missing and not errors:
            return {"resolved_diagnoses": valid, "validation_errors": [],
                    "model_attribution": attribution_from_result(
                        res, agent="quality_reviewer",
                        task_type="quality_review")}
        if attempt == 0:
            user += ("\n上一次输出未通过协议校验："
                     + "；".join(errors + [f"遗漏 {m}" for m in missing])
                     + "。请逐条补齐 category/status/before_evidence/"
                     "after_evidence/reasoning/confidence，证据逐字引用。")
    return {"resolved_diagnoses": valid, "validation_errors": errors,
            "model_attribution": attribution_from_result(
                res, agent="quality_reviewer", task_type="quality_review")}


async def _independent_review(db: Database, *, project_id: str,
                              project_name: str, chapter: dict, text: str,
                              title: str, task_id: str, round_no: int,
                              version_number: int,
                              compare_docs: list[dict],
                              call_limit_override: int | None = None) -> dict:
    """独立复审：六维质量 + 原创 + 合规三路并行（复用现有审查 Agent）。"""
    ctx = {"project_id": project_id, "project_name": project_name,
           "chapter_number": chapter.get("chapter_number"),
           "bible": {}, "characters": [], "chapter_plan": {}}
    sim = checks.originality_similarity(text, compare_docs)
    q, o, c = await _gather_cancel_orphans([
        quality_review_agent(db, ctx, text, title, task_id=task_id,
                             round_no=round_no,
                             version_number=version_number,
                             call_limit_override=call_limit_override),
        originality_review_agent(db, ctx, text, task_id=task_id,
                                 round_no=round_no,
                                 version_number=version_number,
                                 compare_docs=sim["top"],
                                 call_limit_override=call_limit_override),
        compliance_review_agent(
            db, ctx, text, task_id=task_id, round_no=round_no,
            version_number=version_number,
            prefilter_hits=checks.compliance_prefilter(text),
            call_limit_override=call_limit_override)])
    summary = _review_summary(q, o, c)
    summary["model_attribution"] = {
        "quality": q.get("model_attribution"),
        "originality": o.get("model_attribution"),
        "compliance": c.get("model_attribution")}
    return summary


def suggest_variants(chapters: list[dict],
                       diagnosis: dict | None = None) -> dict:
    """可选结构建议：仅诊断出骨架同构/章首雷同的章才给建议池，
    且只是建议不强制采用；无相关诊断的章不分配任何结构/章首。
    建议按章号错开仅为避免建议本身雷同，模型可完全不用。"""
    out = {}
    for c in chapters:
        cats = {str(d.get("category") or "").split("·")[0]
                for d in ((diagnosis or {}).get(c["_id"]) or {})
                .get("categories") or []}
        if not cats & {"结构骨架同构", "章首句式雷同"}:
            continue
        n = int(c.get("chapter_number") or 1)
        out[c["_id"]] = {
            "chapter_id": c["_id"], "chapter_number": c.get("chapter_number"),
            "optional": True,
            "variant_suggestions": [
                SUGGESTED_VARIANTS[(n + k) % len(SUGGESTED_VARIANTS)]
                for k in range(3)],
            "opening_suggestions": [
                SUGGESTED_OPENINGS[(n + k) % len(SUGGESTED_OPENINGS)]
                for k in range(3)]}
    return out


async def _project_chapters(db: Database, project_id: str) -> list[dict]:
    return [c async for c in db.col("chapters").find(
        {"project_id": project_id}).sort("chapter_number", 1)]


FAST_HINTS = ("flash", "mini", "turbo", "fast", "haiku", "lite", "small",
              "8b", "7b", "14b", "32b")
SLOW_HINTS = ("pro", "max", "opus", "ultra", "thinking", "397b", "235b",
              "671b", "reasoner", "o1", "o3")


def _speed_score(cfg: dict) -> int:
    name = f"{cfg.get('name') or ''} {cfg.get('model_name') or ''}".lower()
    score = 0
    score += 10 * sum(h in name for h in FAST_HINTS)
    score -= 10 * sum(h in name for h in SLOW_HINTS)
    if cfg.get("thinking_mode") == "enabled":
        score -= 5
    return score


async def pick_detemplate_model(db: Database, project_id: str,
                                model_id: str | None = None) -> dict:
    """润色模型选择：界面显式选 > 润色任务分配 > 返工分配 > 快模型优先。

    83章批量润色是量产活，默认不走慢 Pro：名称含 flash/mini/turbo
    等优先，pro/max/大参数模型靠后（仍作备用链）。
    """
    chain = await resolve_chain(db, "detemplate_polish", project_id,
                                model_id=model_id)
    if model_id:
        chosen = next((c for c in chain if c["_id"] == model_id), chain[0])
        return {"model_id": chosen["_id"], "cfg": chosen, "source": "手动选择"}
    settings = await db.get_settings()
    assign = settings.get("model_assignments") or {}
    for key, label in (("detemplate_polish", "润色任务分配"),
                       ("chapter_revise", "返工任务分配")):
        mid = assign.get(key)
        chosen = next((c for c in chain if c["_id"] == mid), None)
        if chosen:
            return {"model_id": chosen["_id"], "cfg": chosen, "source": label}
    chosen = max(chain, key=lambda c: (_speed_score(c),
                                       -int(c.get("priority", 100))))
    return {"model_id": chosen["_id"], "cfg": chosen,
            "source": "自动优先快模型"}


async def _avg_latency_seconds(db: Database, model_id: str) -> float | None:
    agg = await db.col("model_usage").aggregate([
        {"$match": {"model_config_id": model_id, "success": True,
                    "latency_ms": {"$gt": 0}}},
        {"$group": {"_id": None, "avg": {"$avg": "$latency_ms"},
                    "n": {"$sum": 1}}}]).to_list(1)
    if agg and agg[0].get("avg"):
        return round(agg[0]["avg"] / 1000, 1)
    return None


async def estimate_detemplate(db: Database, project_id: str, scope: str = "all",
                              max_rounds: int = 2,
                              model_id: str | None = None,
                              chapter_ids: list[str] | None = None) -> dict:
    chapters = _filter_chapter_ids(
        select_scope(await _project_chapters(db, project_id), scope),
        chapter_ids)
    diagnosis = diagnose_chapters(chapters, opening_focus=scope == "opening3")
    unqualified = [c for c in chapters
                   if not diagnosis[c["_id"]]["qualified"]]
    total_chars = sum(len(c.get("content") or "") for c in unqualified)
    est_cost, model_name, priced = 0.0, "", False
    picked = {}
    try:
        picked = await pick_detemplate_model(db, project_id, model_id)
        cfg = picked["cfg"]
        model_name = cfg.get("name") or cfg.get("model_name") or ""
        in_p = float(cfg.get("input_cost_per_1k") or 0)
        out_p = float(cfg.get("output_cost_per_1k") or 0)
        priced = bool(in_p or out_p)
        # 每不合格章每轮：1次改写+原稿/新稿各三路复审（原稿复审可缓存）
        rounds_factor = (1 + 0.5 * max(0, max_rounds - 1)) * 3
        est_cost = round((total_chars * 1.2 / 1000 * in_p
                          + total_chars / 1000 * out_p) * rounds_factor, 4)
    except Exception as e:  # 无可用模型时如实标注估不出
        logger.warning("detemplate estimate no model: %s", e)
    settings = await db.get_settings()
    concurrency = max(1, min(6, int(settings.get("worker_concurrency") or 2)))
    avg_seconds = (await _avg_latency_seconds(db, picked["model_id"])
                   if picked else None)
    eta_seconds = (round(avg_seconds * len(unqualified)
                         * CALLS_PER_CHAPTER_ROUND
                         * (1 + 0.5 * max(0, max_rounds - 1)) / concurrency)
                   if avg_seconds else None)
    return {"scope": scope, "chapter_count": len(chapters),
            "unqualified_count": len(unqualified),
            "qualified_skipped": len(chapters) - len(unqualified),
            "chapter_ids": [c["_id"] for c in chapters],
            "model_id": picked.get("model_id"), "model_source": picked.get("source"),
            "concurrency": concurrency, "avg_chapter_seconds": avg_seconds,
            "eta_seconds": eta_seconds,
            "published_count": sum(1 for c in chapters
                                   if c.get("status") == "PUBLISHED"),
            "total_chars": total_chars, "max_rounds": max_rounds,
            "estimated_calls": int(len(unqualified) * CALLS_PER_CHAPTER_ROUND
                                   * (1 + 0.5 * max(0, max_rounds - 1))),
            "estimated_cost": est_cost, "priced": priced,
            "model_name": model_name,
            "note": ("只改诊断不合格章（合格章跳过）；每章含改写+原稿/新稿"
                     "六维/原创/合规独立复审，按首选模型单价粗估；"
                     "实际以模型用量记录为准" if priced else
                     "模型未配置单价，估不出金额；可在启动时设费用上限，"
                     "单价为 0 时金额上限不生效")}


async def start_detemplate(db: Database, project_id: str, scope: str = "all",
                           max_rounds: int = 2, cost_cap: float = 0,
                           model_id: str | None = None,
                           chapter_ids: list[str] | None = None,
                           signing_mode: str = "semi_serial") -> dict:
    if scope not in SCOPES:
        raise ValueError(f"润色范围不合法：{scope}")
    max_rounds = max(1, min(MAX_ROUNDS_LIMIT, int(max_rounds or 2)))
    cost_cap = _validate_cost_cap(cost_cap)
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    chapters = _filter_chapter_ids(
        select_scope(await _project_chapters(db, project_id), scope),
        chapter_ids)
    if not chapters:
        raise ValueError("没有可润色的章节（正文为空或不在指定范围）")
    active = await db.col("agent_tasks").find_one({
        "project_id": project_id, "task_type": "detemplate_polish",
        "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
    if active:
        # 已有活跃/暂停任务时点「开始」= 按当前设置续跑（换模型生效），
        # 绝不静默返回旧任务让用户以为按钮坏了。
        return await resume_detemplate(
            db, project_id, scope, max_rounds, cost_cap, model_id=model_id,
            chapter_ids=chapter_ids, signing_mode=signing_mode)
    est = await estimate_detemplate(db, project_id, scope, max_rounds,
                                    model_id=model_id,
                                    chapter_ids=chapter_ids)
    task, created = await enqueue_task(
        db, project_id, "detemplate_polish",
        {"scope": scope, "max_rounds": max_rounds, "cost_cap": cost_cap,
         "model_id": est.get("model_id"), "model_name": est.get("model_name"),
         "model_source": est.get("model_source"),
         "estimate": est, "signing_mode": signing_mode,
         "chapter_ids": [c["_id"] for c in chapters]},
        agent="writer")
    if not created:
        # 并发启动撞唯一索引复用了胜者任务：按当前设置续跑应用设置，
        # 不静默返回旧任务让用户以为本次设置已生效。
        return await resume_detemplate(
            db, project_id, scope, max_rounds, cost_cap, model_id=model_id,
            chapter_ids=chapter_ids, signing_mode=signing_mode)
    return task


def _executor_live(task: dict) -> bool:
    lease = task.get("lease_expires_at")
    return bool(task.get("locked_by") and lease and lease > now())


async def resume_detemplate(db: Database, project_id: str, scope: str = "all",
                            max_rounds: int = 2, cost_cap: float = 0,
                            model_id: str | None = None,
                            chapter_ids: list[str] | None = None,
                            signing_mode: str = "semi_serial") -> dict:
    """续跑暂停/失败/僵尸润色任务，并应用当前界面设置（尤其换模型）。

    旧逻辑续跑只清 paused：后端重启后 RUNNING+paused+旧租约无人执行，
    点续跑毫无反应；payload.model_id 还是旧模型（小米不可用也切不掉）。
    这里按状态机处理：活执行体只解暂停（逐章重读 payload 换模型）；
    无活执行体一律回 PENDING 清锁清陈旧 active，worker 重新领取。
    """
    if scope not in SCOPES:
        raise ValueError(f"润色范围不合法：{scope}")
    max_rounds = max(1, min(MAX_ROUNDS_LIMIT, int(max_rounds or 2)))
    cost_cap = _validate_cost_cap(cost_cap)
    task = await db.col("agent_tasks").find_one(
        {"project_id": project_id, "task_type": "detemplate_polish",
         "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING",
                            "FAILED"]}},
        sort=[("created_at", -1)])
    if not task:
        return await start_detemplate(db, project_id, scope, max_rounds,
                                      cost_cap, model_id=model_id,
                                      chapter_ids=chapter_ids, signing_mode=signing_mode)
    # 续跑按当前范围重算 chapter_ids，旧范围不得残留（P0）
    scoped = _filter_chapter_ids(
        select_scope(await _project_chapters(db, project_id), scope),
        chapter_ids)
    est = await estimate_detemplate(
        db, project_id, scope, max_rounds, model_id=model_id,
        chapter_ids=[c["_id"] for c in scoped])
    payload = {**(task.get("payload") or {}), "scope": scope,
               "chapter_ids": [c["_id"] for c in scoped],
               "max_rounds": max_rounds, "cost_cap": cost_cap,
               "model_id": est.get("model_id"),
               "model_name": est.get("model_name"),
               "model_source": est.get("model_source"), "estimate": est,
               "signing_mode": signing_mode}
    update: dict = {"payload": payload, "paused": False,
                    "cancel_requested": False, "updated_at": now()}
    live = task["status"] in ("RUNNING", "REVIEWING", "REVISING") \
        and _executor_live(task)
    if not live:
        # 无活执行体（已暂停落 PENDING / 重启后僵尸 RUNNING / FAILED）：
        # 回队列清旧锁，attempts 归零防 max_attempts 把续跑直接终结。
        update.update({"status": "PENDING", "locked_by": None,
                       "execution_token": None, "lease_expires_at": None,
                       "attempts": 0, "error": None, "finished_at": None})
        detail = dict(((task.get("checkpoint") or {})
                       .get("progress_detail") or {}))
        if detail:
            detail["active_chapters"] = []
            detail["current_chapter_number"] = None
            update["checkpoint.progress_detail"] = detail
    # CAS 补租约快照：读任务与写回之间若已被 worker 重新领取
    # （locked_by/execution_token/lease 变化），绝不能清掉新执行体
    # 的锁或覆盖其 payload；快照不符返回最新状态让前端刷新。
    res = await db.col("agent_tasks").update_one(
        {"_id": task["_id"], "status": task["status"],
         "locked_by": task.get("locked_by"),
         "execution_token": task.get("execution_token"),
         "lease_expires_at": task.get("lease_expires_at")},
        {"$set": update})
    if res.matched_count == 0:  # 状态刚变化，返回最新让前端刷新
        return await latest_detemplate(db, project_id)
    await db.log("去模板化润色",
                 f"润色任务续跑（模型：{est.get('model_name') or '自动'}，"
                 f"{'活执行体解暂停' if live else '回队列重新领取'}）",
                 project_id=project_id, task_id=task["_id"])
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    fresh["_resumed"] = True
    fresh["_executor_live"] = live
    return fresh


async def latest_detemplate(db: Database, project_id: str) -> dict | None:
    task = await db.col("agent_tasks").find_one(
        {"project_id": project_id, "task_type": "detemplate_polish"},
        sort=[("created_at", -1)])
    if task and task.get("paused"):
        # 状态文案一致：已暂停就不能还显示「并发润色中」陈旧 active。
        detail = ((task.get("checkpoint") or {}).get("progress_detail")
                  or {})
        if detail.get("active_chapters") and not _executor_live(task):
            task = {**task, "checkpoint": {**(task.get("checkpoint") or {}),
                    "progress_detail": {**detail, "active_chapters": [],
                                        "current_chapter_number": None}}}
    return task


async def _task_spent(db: Database, task_id: str) -> float:
    agg = await db.col("model_usage").aggregate([
        {"$match": {"task_id": task_id}},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
    return round(agg[0]["cost"], 6) if agg else 0.0


def _opening_sample(content: str) -> str:
    sents = platform_precheck._sentences(content or "")
    return sents[0][:30] if sents else ""


def _problem_chapter_ids(chapters: list[dict], readiness: dict) -> set:
    """第二轮针对性名单：AI味最重 + 同构骨架章 + 章首雷同章。"""
    ids: set = set()
    by_number = {c.get("chapter_number"): c["_id"] for c in chapters}
    for w in (readiness.get("worst_chapters") or []):
        if (w.get("risk_score") or 0) >= 40 and w.get("chapter_number") in by_number:
            ids.add(by_number[w["chapter_number"]])
    fp = readiness.get("structure_fingerprint") or {}
    if (fp.get("same_structure_ratio") or 0) >= 0.4:
        for row in fp.get("chapters") or []:
            if row.get("full_skeleton") == fp.get("dominant_skeleton") \
                    and row.get("chapter_number") in by_number:
                ids.add(by_number[row["chapter_number"]])
    for g in (readiness.get("structure") or {}).get("opening_duplicates") or []:
        for n in g.get("chapters") or []:
            if n in by_number:
                ids.add(by_number[n])
    return ids


def _progress_percent(round_no: int, max_rounds: int, done: int,
                      total: int) -> float:
    """百分比保留一位小数：83章两轮时完成1章=0.5%，不再整数截断成0。"""
    frac = ((round_no - 1) + done / max(1, total)) / max(1, max_rounds)
    return round(min(99.0, 90 * frac), 1)


async def _heartbeat_progress(db: Database, task_id: str, detail: dict, *,
                              worker_id: str | None,
                              execution_token: str | None,
                              started_monotonic: float) -> None:
    """模型长调用期间每10秒刷新当前章已耗时，证明没卡死。"""
    try:
        while True:
            await asyncio.sleep(PROGRESS_HEARTBEAT_SECONDS)
            live = {**detail,
                    "current_elapsed_seconds": round(
                        time.monotonic() - started_monotonic, 1),
                    "heartbeat_at": now().isoformat()}
            query: dict = {"_id": task_id}
            if worker_id:
                query["locked_by"] = worker_id
            if execution_token:
                query["execution_token"] = execution_token
            await db.col("agent_tasks").update_one(
                query, {"$set": {"checkpoint.progress_detail": live,
                                 "updated_at": now()}})
    except asyncio.CancelledError:
        raise
    except Exception:  # 心跳失败不杀润色主流程
        logger.exception("detemplate progress heartbeat failed")


async def run_detemplate(db: Database, task: dict, *,
                         worker_id: str | None = None,
                         execution_token: str | None = None) -> dict:
    """批量润色执行体：checkpoint 断点续跑，暂停/取消在章间生效。"""
    from .production import _pause_if_requested, _save_checkpoint
    task_id, project_id = task["_id"], task.get("project_id")
    payload = task.get("payload") or {}
    scope = payload.get("scope") or "all"
    max_rounds = max(1, min(MAX_ROUNDS_LIMIT, int(payload.get("max_rounds") or 2)))
    cost_cap = _validate_cost_cap(payload.get("cost_cap"))
    signing_mode = payload.get("signing_mode") or "semi_serial"
    cp = dict(task.get("checkpoint") or {})
    cp.setdefault("stage", "detemplate")
    cp.setdefault("round", 1)
    cp.setdefault("done", {})          # {round: [chapter_id]}
    cp.setdefault("results", [])       # 每章结果留痕
    cp.setdefault("before", None)
    cp.setdefault("after_rounds", [])
    cp.setdefault("diagnosis_rounds", [])
    cp.setdefault("review_cache", {})
    cp.setdefault("qualified_skipped", [])
    if cp["before"] is None:
        pre = await publish_precheck(db, project_id, signing_mode=signing_mode)
        cp["before"] = {"score_kind": platform_precheck.SCORE_KIND,
                        "score": pre["signing_readiness"]["score"],
                        "level": pre["signing_readiness"]["level"],
                        "label": pre["signing_readiness"]["label"],
                        "opening_score": (pre["signing_readiness"].get(
                            "opening") or {}).get("score"),
                        "score_breakdown": pre["signing_readiness"].get(
                            "score_breakdown") or []}
    _budget_chapters = len(payload.get("chapter_ids") or [])
    if not _budget_chapters:
        _budget_chapters = len(_filter_chapter_ids(
            select_scope(await _project_chapters(db, project_id), scope),
            payload.get("chapter_ids")))
    # 整批预算覆盖改写+三路复审+语义复审全部调用（>=8次/章/轮）
    call_budget = detemplate_call_budget(_budget_chapters, max_rounds)
    cost_capped = False
    _proj = await db.col("projects").find_one({"_id": project_id}) or {}
    project_name = _proj.get("name") or ""
    cp.setdefault("retry_done", False)
    while cp["round"] <= max_rounds or (
            cp["round"] == max_rounds + 1 and cp.get("retry_active")):
        round_no = cp["round"]
        # chapter_ids 范围全程生效（P0：旧版执行体忽略名单改全书）
        chapters = _filter_chapter_ids(
            select_scope(await _project_chapters(db, project_id), scope),
            payload.get("chapter_ids"))
        if cp.get("retry_active") and round_no > max_rounds:
            failed_ids = {r["chapter_id"] for r in cp["results"]
                          if not r.get("ok") and not r.get("kept_original")}
            ok_ids = {r["chapter_id"] for r in cp["results"] if r.get("ok")}
            chapters = [c for c in chapters
                        if c["_id"] in failed_ids - ok_ids]
            if not chapters:
                break
            diagnosis = diagnose_chapters(chapters, opening_focus=scope == "opening3")
        else:
            if round_no > 1 and scope != "opening3":
                pre = await publish_precheck(db, project_id, signing_mode=signing_mode)
                if pre["signing_readiness"]["level"] == "green":
                    break
            # 诊断→分类→只改不合格章；问题集为空直接停，
            # 绝不退化成全书重改（P0）
            diagnosis = diagnose_chapters(chapters, opening_focus=scope == "opening3")
            unqualified_ids = {cid for cid, d in diagnosis.items()
                               if not d["qualified"]}
            if round_no > 1:
                ok_ids = {r["chapter_id"] for r in cp["results"]
                          if r.get("ok")}
                # 保留原稿是终局判定，不再反复重试烧调用
                unqualified_ids |= {r["chapter_id"] for r in cp["results"]
                                    if not r.get("ok")
                                    and not r.get("kept_original")} - ok_ids
            qualified = [c for c in chapters
                         if c["_id"] not in unqualified_ids]
            for c in qualified:
                if c["_id"] not in cp["qualified_skipped"]:
                    cp["qualified_skipped"].append(c["_id"])
            cp["diagnosis_rounds"].append({
                "round": round_no, "candidate_count": len(chapters),
                "unqualified_count": len(unqualified_ids),
                "qualified_skipped_count": len(qualified),
                "categories": sorted({x["category"] for d in
                                      diagnosis.values()
                                      for x in d["categories"]})})
            if not unqualified_ids:
                break
            chapters = [c for c in chapters
                        if c["_id"] in unqualified_ids]
        suggestions = suggest_variants(chapters, diagnosis)
        done_ids = set(cp["done"].get(str(round_no)) or [])
        total = len(chapters)
        # 仅章首雷同诊断章：给出其他章章首样本供避开同句式（参考非强制）
        forbidden_by_id: dict[str, list[str]] = {}
        for c in chapters:
            cats = {str(d.get("category") or "").split("·")[0]
                    for d in (diagnosis.get(c["_id"]) or {})
                    .get("categories") or []}
            forbidden_by_id[c["_id"]] = (
                [_opening_sample(o.get("content") or "")
                 for o in chapters if o["_id"] != c["_id"]][:12]
                if "章首句式雷同" in cats else [])
        # 并发受全局 worker_concurrency 约束，并封顶防模型限流
        settings = await db.get_settings()
        concurrency = max(1, min(6, int(
            settings.get("worker_concurrency") or 2)))
        semaphore = asyncio.Semaphore(concurrency)
        state_lock = asyncio.Lock()
        active: dict[str, dict] = {}
        stop_new = {"cost": False, "pause": False, "budget": False}
        budget_error: dict = {"error": None}

        async def _pause_requested() -> bool:
            fresh = await db.col("agent_tasks").find_one(
                {"_id": task_id},
                {"paused": 1, "cancel_requested": 1, "locked_by": 1,
                 "execution_token": 1})
            if not fresh:
                return False
            if worker_id and fresh.get("locked_by") not in (None, worker_id):
                raise LeaseLost("任务租约已转移，旧执行体中止")
            if execution_token and fresh.get("execution_token") != execution_token:
                raise LeaseLost("任务租约已转移，旧执行体中止")
            if fresh.get("cancel_requested"):
                raise TaskCancelled("用户取消任务")
            return bool(fresh.get("paused"))

        async def _save_progress(current=None, last=None):
            durations = [r["duration_seconds"] for r in cp["results"]
                         if r.get("duration_seconds")]
            avg = (round(sum(durations) / len(durations), 1)
                   if durations else None)
            remaining = total - len(done_ids)
            percent = _progress_percent(round_no, max_rounds,
                                        len(done_ids), total)
            detail = {
                "round": round_no, "max_rounds": max_rounds,
                "done_in_round": len(done_ids), "total_in_round": total,
                "remaining_in_round": remaining,
                "concurrency": concurrency,
                "active_chapters": sorted(
                    active.values(), key=lambda x: x["chapter_number"] or 0),
                "current_chapter_number": (
                    current.get("chapter_number") if current else
                    (sorted(active.values(),
                            key=lambda x: x["chapter_number"] or 0)[0]
                     ["chapter_number"] if active else None)),
                "current_chapter_title": (
                    current.get("title") or "" if current else ""),
                "current_started_at": (
                    current.get("started_at") if current else None),
                "last_chapter_number": (
                    last.get("chapter_number") if last else None),
                "last_chapter_seconds": (
                    last.get("duration_seconds") if last else None),
                "avg_chapter_seconds": avg,
                "eta_seconds": (round(avg * remaining / concurrency)
                                if avg else None),
                "percent": percent, "scope": scope, "cost_cap": cost_cap,
                "spent": await _task_spent(db, task_id),
                "before": cp["before"], "heartbeat_at": now().isoformat()}
            cp["progress_detail"] = detail
            await _save_checkpoint(
                db, task_id, cp, locked_by=worker_id,
                execution_token=execution_token, progress=percent)
            return detail

        async def _one(idx: int, chapter: dict):
            nonlocal cost_capped
            # 优雅暂停：不再在 gather 里抛 TaskPaused 取消在途 6 章，
            # 等待章直接返回、在途章跑完落版本，然后整批停在断点。
            if chapter["_id"] in done_ids or stop_new["cost"] \
                    or stop_new["pause"] or stop_new["budget"]:
                return
            if await _pause_requested():
                stop_new["pause"] = True
                return
            async with semaphore:
                if chapter["_id"] in done_ids or stop_new["cost"] \
                        or stop_new["pause"] or stop_new["budget"]:
                    return
                if await _pause_requested():
                    stop_new["pause"] = True
                    return
                if cost_cap > 0 and await _task_spent(db, task_id) >= cost_cap:
                    stop_new["cost"] = True
                    cost_capped = True
                    return
                assign = suggestions.get(chapter["_id"]) or {}
                result_row = {
                    "chapter_id": chapter["_id"],
                    "chapter_number": chapter.get("chapter_number"),
                    "round": round_no, "variant_suggestion_optional": bool(assign),
                    "diagnosis": (diagnosis.get(chapter["_id"]) or {})
                    .get("categories") or [],
                    "published": chapter.get("status") == "PUBLISHED"}
                started = time.monotonic()
                current = {"chapter_number": chapter.get("chapter_number"),
                           "title": chapter.get("title") or "",
                           "started_at": now().isoformat()}
                async with state_lock:
                    active[chapter["_id"]] = current
                    await _save_progress(current=current)
                heartbeat = asyncio.create_task(_heartbeat_progress(
                    db, task_id, dict(cp["progress_detail"]),
                    worker_id=worker_id, execution_token=execution_token,
                    started_monotonic=started))
                try:
                    fresh = await db.col("chapters").find_one(
                        {"_id": chapter["_id"]})
                    # 逐章重读 payload：暂停换模型后续跑/解暂停即生效，
                    # 不再被启动时快照的旧模型（如不可用的小米）锁死。
                    _t = await db.col("agent_tasks").find_one(
                        {"_id": task_id}, {"payload": 1})
                    live_model_id = ((_t or {}).get("payload") or {}).get(
                        "model_id", payload.get("model_id"))
                    attempt_no = 1
                    if cp.get("retry_active") and round_no > max_rounds:
                        attempt_no = 2
                        chain = await resolve_chain(
                            db, "detemplate_polish", project_id)
                        alternates = [c["_id"] for c in chain
                                      if c["_id"] != live_model_id]
                        if alternates:
                            live_model_id = alternates[0]
                            result_row["retry_model_id"] = live_model_id
                    try:
                        out = await asyncio.wait_for(
                            detemplate_agent(
                                db, project_id=project_id, chapter=fresh,
                                variant_suggestions=assign.get(
                                    "variant_suggestions") or [],
                                opening_suggestions=assign.get(
                                    "opening_suggestions") or [],
                                forbidden_openings=forbidden_by_id[chapter["_id"]],
                                round_no=round_no,
                                task_id=task_id,
                                call_limit_override=call_budget,
                                model_id=live_model_id,
                                attempt=attempt_no,
                                diagnosis=result_row["diagnosis"],
                                focus="opening" if scope == "opening3" else None),
                            timeout=CHAPTER_TIMEOUT_SECONDS)
                    except asyncio.TimeoutError:
                        raise ValueError(
                            f"单章润色超时（>{CHAPTER_TIMEOUT_SECONDS}秒），"
                            "已跳过本章继续下一章")
                    new_text = (out.get("content") or "").strip()
                    orig_words = count_cjk_words(fresh.get("content") or "")
                    new_words = count_cjk_words(new_text)
                    if not new_text or new_words < orig_words * 0.6 \
                            or new_words > orig_words * 1.45:
                        raise ValueError(
                            f"润色稿字数异常（{orig_words}→{new_words}），保留原稿")
                    before_risk = platform_precheck.analyze_ai_flavor(
                        fresh.get("content") or "")["risk_score"]
                    after_risk = platform_precheck.analyze_ai_flavor(
                        new_text)["risk_score"]
                    # 独立复审原稿 vs 新稿（六维/原创/合规）→对比选优；
                    # 原稿复审按内容哈希缓存，跨轮不重复调用
                    compare_docs = [
                        {"chapter_id": c["_id"], "project_id": project_id,
                         "chapter_number": c.get("chapter_number"),
                         "title": c.get("title") or "",
                         "content": c.get("content") or ""}
                        for c in chapters if c["_id"] != chapter["_id"]]
                    orig_hash = hashlib.sha256(
                        (fresh.get("content") or "").encode()).hexdigest()[:16]
                    cache_key = f"{chapter['_id']}:{orig_hash}"
                    before_review = cp["review_cache"].get(cache_key)
                    review_tasks = []
                    if before_review is None:
                        review_tasks.append(_independent_review(
                            db, project_id=project_id,
                            project_name=project_name, chapter=fresh,
                            text=fresh.get("content") or "",
                            title=fresh.get("title") or "",
                            task_id=task_id, round_no=round_no,
                            version_number=int(
                                fresh.get("version_count") or 1),
                            compare_docs=compare_docs,
                            call_limit_override=call_budget))
                    review_tasks.append(_independent_review(
                        db, project_id=project_id,
                        project_name=project_name, chapter=fresh,
                        text=new_text, title=fresh.get("title") or "",
                        task_id=task_id, round_no=round_no,
                        version_number=int(
                            fresh.get("version_count") or 1) + 1,
                        compare_docs=compare_docs,
                        call_limit_override=call_budget))
                    reviews = await _gather_cancel_orphans(review_tasks)
                    if before_review is None:
                        before_review, after_review = reviews
                        async with state_lock:
                            cp["review_cache"][cache_key] = before_review
                    else:
                        after_review = reviews[0]
                    # 逐问题语义复审：resolved_diagnoses 唯一生产者；
                    # 无此步 major 信号消失只能待复审、永不正式采用
                    semantic = await _diagnosis_semantic_review(
                        db, project_id=project_id, task_id=task_id,
                        diagnosis=result_row["diagnosis"],
                        before_text=fresh.get("content") or "",
                        after_text=new_text,
                        call_limit_override=call_budget)
                    after_review = {**after_review,
                                    "resolved_diagnoses":
                                        semantic["resolved_diagnoses"],
                                    "resolved_validation_errors":
                                        semantic["validation_errors"],
                                    "diagnosis_review_attribution":
                                        semantic["model_attribution"]}
                    decision = choose_better(
                        before_review, after_review, before_risk,
                        after_risk, diagnosis=result_row["diagnosis"],
                        before_text=fresh.get("content") or "",
                        after_text=new_text)
                    effect = {
                        "ai_risk_before": before_risk,
                        "ai_risk_after": after_risk,
                        "ai_risk_delta": round(before_risk - after_risk, 1),
                        "quality_before": before_review.get("quality_total"),
                        "quality_after": after_review.get("quality_total"),
                        "decision": decision["adoption_status"],
                        "pending_categories":
                            decision["pending_categories"],
                        "deterministic_improvement_categories":
                            decision["deterministic_improvement_categories"],
                        "resolved_diagnoses":
                            decision["resolved_diagnoses"],
                        "resolved_validation_errors":
                            decision["resolved_validation_errors"],
                        "decision_reasons": decision["reasons"],
                        "diagnosed_categories":
                            decision["diagnosed_categories"],
                        "problem_states": decision["problem_states"],
                        "resolved_categories":
                            decision["resolved_categories"],
                        "signal_removed_categories":
                            decision["signal_removed_categories"],
                        "unresolved_categories":
                            decision["unresolved_categories"],
                        "unverifiable_categories":
                            decision["unverifiable_categories"],
                        "substantive_improvement":
                            decision["substantive_improvement"],
                        "before_composite": decision["before_composite"],
                        "after_composite": decision["after_composite"]}
                    result_row.update({
                        "before_review": before_review,
                        "after_review": after_review, "effect": effect})
                    if not decision["accept"]:
                        result_row["kept_original"] = True
                        if decision["pending_semantic_review"]:
                            result_row["pending_semantic_review"] = True
                        raise ValueError(
                            ("待语义复审，不覆盖原稿："
                             if decision["pending_semantic_review"]
                             else "复审不如原稿，保留原稿：")
                            + "；".join(decision["reasons"]))
                    # 落库前 fencing：租约已转移/用户取消立即中止，
                    # 旧执行体不得写版本或覆盖章节（暂停不拦在途章）。
                    await _pause_requested()
                    latest = await db.col("chapter_versions").find_one(
                        {"chapter_id": chapter["_id"]},
                        sort=[("version_number", -1)])
                    new_ver_no = int((latest or {}).get("version_number")
                                     or fresh.get("version_count") or 0) + 1
                    ver = await _add_version(
                        db, chapter["_id"], project_id,
                        chapter.get("chapter_number"), new_ver_no,
                        fresh.get("title") or out.get("title") or "", new_text,
                        "detemplate_polish", task_id,
                        extra={"detemplate_round": round_no,
                               "variant_suggestion_optional": bool(assign),
                               "ai_risk_before": before_risk,
                               "ai_risk_after": after_risk,
                               "diagnosis": result_row["diagnosis"],
                               "before_review": before_review,
                               "after_review": after_review,
                               "effect": effect,
                               "source_version": fresh.get("version_count"),
                               "model_attribution": out.get("model_attribution")},
                        fencing={"locked_by": worker_id,
                                 "execution_token": execution_token})
                    if ver.get("content") != new_text:
                        raise ValueError("版本号被占用，润色稿未落库，保留原稿")
                    update = {"content": new_text, "word_count": new_words,
                              "current_version_id": ver["_id"],
                              "version_count": new_ver_no,
                              "updated_at": now()}
                    if fresh.get("status") == "PUBLISHED":
                        update["platform_replace_pending"] = True
                        update["platform_replace_version"] = new_ver_no
                        result_row["needs_platform_replace"] = True
                    # CAS 写回：章节在润色期间被并发修改（正文/版本
                    # 已变）时绝不覆盖最新稿，本章跳过留痕。
                    cas = await db.col("chapters").update_one(
                        {"_id": chapter["_id"],
                         "content": fresh.get("content"),
                         "version_count": fresh.get("version_count")},
                        {"$set": update})
                    if cas.matched_count == 0:
                        raise ValueError(
                            "章节在润色期间已被并发修改，保留最新稿，"
                            "润色稿未覆盖")
                    result_row.update({"ok": True,
                                       "version_number": new_ver_no,
                                       "ai_risk_before": before_risk,
                                       "ai_risk_after": after_risk})
                except (TaskPaused, TaskCancelled, LeaseLost):
                    raise
                except (BudgetExceeded, CallLimitExceeded) as e:
                    # 预算类异常停批不吞：不再启动新章、不记为单章
                    # 失败跳过、不标 done（调高上限后从断点续跑本章），
                    # 在途章落定后整批上抛，任务置 FAILED 可续跑。
                    logger.warning("detemplate budget stop at chapter %s: %s",
                                   chapter.get("chapter_number"), e)
                    stop_new["budget"] = True
                    if budget_error["error"] is None:
                        budget_error["error"] = e
                    result_row.update({"ok": False, "budget_exceeded": True,
                                       "error": str(e)[:300]})
                except Exception as e:  # 单章失败跳过不停批
                    logger.warning("detemplate chapter %s failed: %s",
                                   chapter.get("chapter_number"), e)
                    result_row.update({"ok": False, "error": str(e)[:300]})
                finally:
                    heartbeat.cancel()
                    try:
                        await heartbeat
                    except (asyncio.CancelledError, Exception):
                        pass
                result_row["duration_seconds"] = round(
                    time.monotonic() - started, 1)
                async with state_lock:
                    active.pop(chapter["_id"], None)
                    cp["results"].append(result_row)
                    if not result_row.get("budget_exceeded"):
                        done_ids.add(chapter["_id"])
                        cp["done"][str(round_no)] = sorted(done_ids)
                    await _save_progress(last=result_row)

        while True:
            pending = [c for c in chapters if c["_id"] not in done_ids]
            if not pending or stop_new["cost"] or stop_new["budget"]:
                break
            stop_new["pause"] = False
            tasks = [asyncio.create_task(_one(chapters.index(c), c))
                     for c in pending]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            if stop_new["budget"]:
                break
            if not stop_new["pause"]:
                break
            if await _pause_requested():
                # 真暂停：清陈旧 active 后停断点，状态文案与实际一致
                active.clear()
                await _save_progress()
                raise TaskPaused("用户暂停任务")
            # 暂停期间已被续跑解开：继续跑剩余章，不退出执行体
        cost_capped = cost_capped or stop_new["cost"]
        if budget_error["error"] is not None:
            # 预算停批：先落 checkpoint 断点再上抛，任务 FAILED 后
            # 调高费用/调用上限续跑从未完成章继续，不重烧已完成章。
            active.clear()
            await _save_progress()
            raise budget_error["error"]
        # 本轮结束重跑预检对比
        pre = await publish_precheck(db, project_id, signing_mode=signing_mode)
        readiness = pre["signing_readiness"]
        cp["after_rounds"].append(
            {"round": round_no, "score": readiness["score"],
             "level": readiness["level"], "label": readiness["label"],
             "score_breakdown": readiness.get("score_breakdown") or [],
             "score_delta_breakdown": platform_precheck.compare_readiness(
                 cp["before"], readiness)})
        await _save_checkpoint(db, task_id, cp, locked_by=worker_id,
                               execution_token=execution_token)
        if cost_capped or readiness["level"] == "green":
            break
        if round_no >= max_rounds:
            # 失败章自动重试一轮并换模型（实证失败跳过7章无人再管）
            ok_ids = {r["chapter_id"] for r in cp["results"] if r.get("ok")}
            failed_ids = {r["chapter_id"] for r in cp["results"]
                          if not r.get("ok")
                          and not r.get("kept_original")} - ok_ids
            if failed_ids and not cp.get("retry_done"):
                cp["retry_done"] = True
                cp["retry_active"] = True
                cp["round"] = round_no + 1
                continue
            break
        cp["round"] = round_no + 1
    final = await publish_precheck(db, project_id, signing_mode=signing_mode)
    readiness = final["signing_readiness"]
    ok_rows = [r for r in cp["results"] if r.get("ok")]
    kept_rows = [r for r in cp["results"] if r.get("kept_original")]
    result = {
        "scope": scope, "rounds_run": len(cp["after_rounds"]),
        "score_kind": platform_precheck.SCORE_KIND,
        "diagnosis_rounds": cp.get("diagnosis_rounds") or [],
        "qualified_skipped_count": len(cp.get("qualified_skipped") or []),
        "kept_original_count": len({r["chapter_id"] for r in kept_rows}
                                   - {r["chapter_id"] for r in ok_rows}),
        "pending_semantic_review_count": len(
            {r["chapter_id"] for r in cp["results"]
             if r.get("pending_semantic_review")}
            - {r["chapter_id"] for r in ok_rows}),
        "reference_only": True,
        "sample_validation": _sample_validation(cp, scope),
        "opening_validation": (
            {"before_opening_score": cp["before"].get("opening_score"),
             "after_opening_score": (readiness.get("opening") or {}).get(
                 "score"),
             "remaining_fixes": (readiness.get("opening") or {}).get(
                 "fixes") or [],
             "reference_only": True,
             "note": "开篇专项分是文本风险指标（非官方评分），只当参考"}
            if scope == "opening3" else None),
        "per_chapter_effect": [
            {"chapter_number": r.get("chapter_number"),
             "round": r.get("round"), "ok": bool(r.get("ok")),
             "kept_original": bool(r.get("kept_original")),
             "pending_semantic_review": bool(
                 r.get("pending_semantic_review")),
             "diagnosis": r.get("diagnosis") or [],
             "effect": r.get("effect"),
             "error": r.get("error")} for r in cp["results"]],
        "before": cp["before"],
        "after": {"score": readiness["score"], "level": readiness["level"],
                  "label": readiness["label"]},
        "after_rounds": cp["after_rounds"],
        "polished_count": len({r["chapter_id"] for r in ok_rows}),
        "failed_count": len({r["chapter_id"] for r in cp["results"]
                              if not r.get("ok")
                              and not r.get("kept_original")}
                             - {r["chapter_id"] for r in ok_rows}),
        "recovered_count": len(
            {r["chapter_id"] for r in cp["results"] if not r.get("ok")}
            & {r["chapter_id"] for r in ok_rows}),
        "score_delta_breakdown": platform_precheck.compare_readiness(
            cp["before"], readiness),
        "needs_platform_replace": sorted({
            r["chapter_number"] for r in ok_rows
            if r.get("needs_platform_replace")}),
        "spent": await _task_spent(db, task_id), "cost_cap": cost_cap,
        "cost_capped": cost_capped,
        "reached_green": readiness["level"] == "green",
        "note": ("文本风险指标已绿灯（非官方评分，不承诺平台过审）"
                 if readiness["level"] == "green" else
                 "未达绿灯：已达轮次/费用上限，剩余问题见发布预检修改清单"
                 if cost_capped or len(cp["after_rounds"]) >= max_rounds else
                 "未达绿灯，见发布预检修改清单"),
    }
    cp["stage"] = "done"
    cp["result"] = result
    await _save_checkpoint(db, task_id, cp, locked_by=worker_id,
                           execution_token=execution_token,
                           progress=100, result=result)
    fresh = await db.col("agent_tasks").find_one({"_id": task_id})
    expect = {}
    if worker_id:
        expect["locked_by"] = worker_id
    if execution_token:
        expect["execution_token"] = execution_token
    if fresh and fresh.get("status") not in ("APPROVED", "FAILED"):
        await db.transition_task(
            fresh, "APPROVED",
            f"去模板化批量润色完成：就绪度 {cp['before']['score']}→"
            f"{readiness['score']}分（{readiness['label']}）",
            expect=expect or None)
    return result


def _sample_validation(cp: dict, scope: str) -> dict | None:
    """前三章样章验证报告：真提升才建议全书跑。

    scope=first3 时生成：逐章诊断/复审/选优效果汇总，接受章数与
    综合分变化为正才建议全书；就绪度未与真实拒签对标，只当参考。
    """
    if scope != "first3":
        return None
    rows = [r for r in cp.get("results") or [] if r.get("effect")]
    accepted = [r for r in rows if r.get("ok")]
    deltas = [r["effect"]["after_composite"]
              - r["effect"]["before_composite"] for r in accepted]
    improved = bool(accepted) and sum(deltas) > 0
    return {"sample_chapters": sorted({r["chapter_number"] for r in rows}),
            "accepted_count": len({r["chapter_id"] for r in accepted}),
            "kept_original_count": len(
                {r["chapter_id"] for r in rows if r.get("kept_original")}),
            "composite_delta_total": round(sum(deltas), 1),
            "recommend_full_book": improved,
            "advice": ("样章复审综合分真提升，可全书跑（就绪度仅参考，"
                       "未与真实拒签对标）" if improved else
                       "样章未见真提升，先别全书跑：看逐章诊断/复审报告"
                       "调整模型或改法再验"),
            "reference_only": True}


async def rollback_chapter_version(db: Database, chapter_id: str,
                                   version_number: int) -> dict:
    """回滚到指定历史版本（润色不满意时恢复，历史版本不删）。"""
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    if not chapter:
        raise ValueError("章节不存在")
    ver = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "version_number": int(version_number)})
    if not ver:
        raise ValueError(f"第{version_number}版不存在")
    update = {"content": ver.get("content") or "",
              "title": ver.get("title") or chapter.get("title"),
              "word_count": count_cjk_words(ver.get("content") or ""),
              "current_version_id": ver["_id"],
              "version_count": int(version_number),
              "updated_at": now()}
    if chapter.get("status") == "PUBLISHED":
        update["platform_replace_pending"] = True
        update["platform_replace_version"] = int(version_number)
    await db.col("chapters").update_one({"_id": chapter_id}, {"$set": update})
    await db.log("去模板化润色",
                 f"第{chapter.get('chapter_number')}章回滚到 v{version_number}",
                 project_id=chapter.get("project_id"))
    return await db.col("chapters").find_one({"_id": chapter_id})


async def rollback_to_original(db: Database, chapter_id: str) -> dict:
    """变差章一键回滚原版：回到润色前的 source_version（历史不删）。

    只允许当前正文就是最新润色版时回滚；已有更新版本时拒绝，
    避免把润色之后的人工修改一并冲掉。
    """
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    if not chapter:
        raise ValueError("章节不存在")
    latest = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "source": "detemplate_polish"},
        sort=[("version_number", -1)])
    if not latest:
        raise ValueError("该章没有润色版本，无需回滚")
    polish_ver = int(latest.get("version_number") or 0)
    current_ver = int(chapter.get("version_count") or 0)
    if current_ver < polish_ver:
        raise ValueError("该章已回滚到润色前版本")
    if current_ver > polish_ver:
        raise ValueError("润色后已有更新版本，请在版本历史里手动回滚")
    source_ver = latest.get("source_version")
    if source_ver is not None and int(source_ver) < polish_ver:
        target = int(source_ver)
    else:
        prev = await db.col("chapter_versions").find_one(
            {"chapter_id": chapter_id,
             "version_number": {"$lt": polish_ver}},
            sort=[("version_number", -1)])
        target = int(prev["version_number"]) if prev else None
    if not target:
        raise ValueError("找不到润色前的原版，无法回滚")
    updated = await rollback_chapter_version(db, chapter_id, target)
    return {"chapter_id": chapter_id,
            "chapter_number": chapter.get("chapter_number"),
            "polish_version": polish_ver, "original_version": target,
            "current_version": updated.get("version_count")}


async def changed_chapters(db: Database, project_id: str) -> dict:
    """润色改动章清单：哪些章改过、改成哪版、要不要去后台替换。

    数据源是 chapter_versions 里 source=detemplate_polish 的版本记录
    （含历史批次，Qin 83 章那批也查得到），每章取最新润色版。
    已替换状态存章节 platform_replaced_version，勾选后进度可查。
    """
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    versions = [v async for v in db.col("chapter_versions").find(
        {"project_id": project_id, "source": "detemplate_polish"})
        .sort([("chapter_number", 1), ("version_number", 1)])]
    latest: dict[str, dict] = {}
    rounds: dict[str, int] = {}
    for v in versions:
        latest[v["chapter_id"]] = v
        rounds[v["chapter_id"]] = rounds.get(v["chapter_id"], 0) + 1
    chapters = {c["_id"]: c for c in await _project_chapters(db, project_id)}
    # 原版版本号：润色版记录的 source_version 优先，历史批次没有时
    # 取润色版之前最大的版本号（供变差章一键回滚原版）
    all_versions: dict[str, list[int]] = {}
    async for av in db.col("chapter_versions").find(
            {"project_id": project_id},
            {"chapter_id": 1, "version_number": 1}):
        all_versions.setdefault(av["chapter_id"], []).append(
            int(av.get("version_number") or 0))
    rows = []
    for cid, v in latest.items():
        c = chapters.get(cid)
        if not c:
            continue
        ver_no = int(v.get("version_number") or 0)
        # _add_version 把 extra 合并到版本文档顶层
        effect = v.get("effect") or {}
        replaced = int(c.get("platform_replaced_version") or 0) >= ver_no \
            and ver_no > 0
        published = c.get("status") == "PUBLISHED"
        needs = bool(c.get("platform_replace_pending")) or (
            published and not replaced)
        current_ver = int(c.get("version_count") or 0)
        rolled_back = 0 < current_ver < ver_no
        source_ver = v.get("source_version")
        if source_ver is not None and int(source_ver) < ver_no:
            original_ver = int(source_ver)
        else:
            prev = [n for n in all_versions.get(cid, []) if n < ver_no]
            original_ver = max(prev) if prev else None
        graded = grade_polish_effect(v.get("ai_risk_before"),
                                     v.get("ai_risk_after"), effect)
        rows.append({
            "chapter_id": cid,
            "chapter_number": c.get("chapter_number"),
            "title": c.get("title") or v.get("title") or "",
            "version_number": ver_no,
            "current_version": c.get("version_count"),
            "is_current": current_ver == ver_no,
            "rolled_back": rolled_back,
            "original_version": original_ver,
            "can_rollback_original": bool(
                graded["effect_grade"] == "worse"
                and current_ver == ver_no and original_ver),
            **graded,
            "export_recommended": bool(
                graded["export_recommended"] and not rolled_back),
            "polish_rounds": rounds.get(cid, 1),
            "published": published,
            # 已回滚但变差版已替换到平台：需去后台换回原版，不能标无需替换
            "needs_platform_replace": bool(
                (needs and not replaced and not rolled_back)
                or (rolled_back and replaced and published)),
            "replaced": replaced and not rolled_back,
            "replaced_at": c.get("platform_replaced_at"),
            "ai_risk_before": v.get("ai_risk_before"),
            "ai_risk_after": v.get("ai_risk_after"),
            "effect": {
                "quality_before": effect.get("quality_before"),
                "quality_after": effect.get("quality_after"),
                "before_composite": effect.get("before_composite"),
                "after_composite": effect.get("after_composite"),
                "decision": effect.get("decision"),
            } if effect else None,
            "polished_at": v.get("created_at"),
        })
    rows.sort(key=lambda r: r["chapter_number"] or 0)
    grade_counts = {g: sum(1 for r in rows if r["effect_grade"] == g)
                    for g in EFFECT_GRADE_LABELS}
    return {
        "project_id": project_id,
        "project_name": project.get("name") or "",
        "total_changed": len(rows),
        "needs_replace_count": sum(1 for r in rows
                                    if r["needs_platform_replace"]),
        "replaced_count": sum(1 for r in rows if r["replaced"]),
        "grade_counts": grade_counts,
        "exportable_count": sum(1 for r in rows
                                if r["export_recommended"]),
        "chapters": rows,
        "note": ("效果分级：有复审综合分按综合分变化 ±"
                 f"{EFFECT_COMPOSITE_THRESHOLD:g} 判，无复审按 AI味变化 "
                 f"±{EFFECT_AI_RISK_THRESHOLD:g} 判，阈值内为无变化。"
                 "导出默认只含明显改善章；变差章建议不替换，"
                 "可一键回滚原版。改动章以润色版本记录为准"
                 "（含历史批次）；是否需后台替换以你后台实际为准。"),
    }


async def mark_chapter_replaced(db: Database, chapter_id: str,
                                replaced: bool) -> dict:
    """勾选/取消「已在平台后台替换」，进度落章节字段可查。"""
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    if not chapter:
        raise ValueError("章节不存在")
    latest = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "source": "detemplate_polish"},
        sort=[("version_number", -1)])
    if not latest:
        raise ValueError("该章没有润色版本，无需标记替换")
    ver_no = int(latest.get("version_number") or 0)
    if replaced:
        update = {"platform_replaced_version": ver_no,
                  "platform_replaced_at": now(),
                  "platform_replace_pending": False,
                  "updated_at": now()}
    else:
        update = {"platform_replaced_version": 0,
                  "platform_replaced_at": None,
                  "platform_replace_pending":
                      chapter.get("status") == "PUBLISHED",
                  "updated_at": now()}
    await db.col("chapters").update_one({"_id": chapter_id},
                                        {"$set": update})
    await db.log("去模板化润色",
                 f"第{chapter.get('chapter_number')}章"
                 f"{'已标记后台替换完成' if replaced else '取消已替换标记'}"
                 f"（润色版 v{ver_no}）",
                 project_id=chapter.get("project_id"))
    report = await changed_chapters(db, chapter.get("project_id"))
    row = next((r for r in report["chapters"]
                if r["chapter_id"] == chapter_id), None)
    return {"chapter": row, "replaced_count": report["replaced_count"],
            "total_changed": report["total_changed"],
            "needs_replace_count": report["needs_replace_count"]}


async def chapter_polish_publish_text(db: Database,
                                      chapter_id: str) -> dict:
    """单章润色正文（可直接粘贴后台，段间空行，不含模型名）。"""
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    if not chapter:
        raise ValueError("章节不存在")
    latest = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "source": "detemplate_polish"},
        sort=[("version_number", -1)])
    if not latest:
        raise ValueError("该章没有润色版本")
    # 合规红线：合规未通过章不给可粘贴发布文本（与质量分开）
    comp = await db.col("compliance_checks").find_one(
        {"chapter_id": chapter_id}, sort=[("created_at", -1)])
    if chapter.get("compliance_blocked") or (
            comp is not None and not comp.get("passed")):
        raise ValueError(
            f"第{chapter.get('chapter_number')}章合规未通过（平台红线），"
            "阻断导出/复制发布文本；须改稿复审通过后才能替换发布")
    # 当前正文若已是润色版或更新版本，以当前正文为准；否则用润色版
    if int(chapter.get("version_count") or 0) >= int(
            latest.get("version_number") or 0):
        title, content = chapter.get("title"), chapter.get("content")
        ver_no = chapter.get("version_count")
    else:
        title, content = latest.get("title"), latest.get("content")
        ver_no = latest.get("version_number")
    gate_hard = [i for i in checks.chapter_gate_issues(
        content or "", title or "")
        if i.get("severity") in ("major", "critical")]
    if gate_hard:
        raise ValueError(
            f"第{chapter.get('chapter_number')}章确定性门禁未通过，"
            "阻断导出/复制发布文本：" + "；".join(
                f"{i['type']}：{i['evidence']}" for i in gate_hard))
    return {"chapter_id": chapter_id,
            "chapter_number": chapter.get("chapter_number"),
            "title": title or "", "version_number": ver_no,
            "publish_text": format_publish_text(
                title or "", content or "",
                chapter.get("chapter_number"))}


async def export_changed_package(db: Database, project_id: str,
                                 only_unreplaced: bool = False,
                                 include_unchanged: bool = False) -> tuple:
    """一键导出改动章发布包：按章号 txt + 改动清单 + manifest。

    默认只导出明显改善章；include_unchanged=True 时连无变化/效果
    未知章一起导出；变差章与已回滚章永不进批量导出包。
    返回 (zip_bytes, filename)。正文为可粘贴格式，不含模型归属。
    """
    report = await changed_chapters(db, project_id)
    allowed = {"improved"} | ({"unchanged", "unknown"}
                              if include_unchanged else set())
    rows = [r for r in report["chapters"]
            if r["effect_grade"] in allowed and not r["rolled_back"]
            and (not only_unreplaced or not r["replaced"])]
    if not rows:
        raise ValueError(
            "没有可导出的明显改善章（可勾选包含无变化章再导出）"
            if not include_unchanged else
            "没有可导出的改动章（可能已全部标记替换）")
    buf = io.BytesIO()
    manifest = []
    blocked_rows = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for r in rows:
            try:
                text = await chapter_polish_publish_text(db, r["chapter_id"])
            except ValueError as e:
                blocked_rows.append({"chapter_number": r["chapter_number"],
                                     "reason": str(e)})
                continue
            safe = re.sub(r'[\\/:*?"<>|\s]+', "_",
                          r["title"] or "untitled")[:30]
            fname = (f"chapters/chapter_{int(r['chapter_number']):04d}"
                     f"_{safe}.txt")
            zf.writestr(fname, text["publish_text"])
            manifest.append({**{k: r[k] for k in (
                "chapter_id", "chapter_number", "title", "version_number",
                "published", "needs_platform_replace", "replaced",
                "effect_grade", "effect_grade_label", "effect_delta")},
                "file": fname})
        if blocked_rows and not manifest:
            raise ValueError("可导出章全部被门禁阻断：" + "；".join(
                b["reason"] for b in blocked_rows[:5]))
        gc = report["grade_counts"]
        lines = [f"# 润色改动章清单 · {report['project_name']}", "",
                 f"本包共 {len(manifest)} 章"
                 + (f"（{len(blocked_rows)} 章被门禁阻断未导出："
                    + "、".join(f"第{b['chapter_number']}章"
                                for b in blocked_rows) + "）"
                    if blocked_rows else "")
                 + ("（含无变化章）" if include_unchanged
                    else "（仅明显改善章）")
                 + ("（仅未替换）" if only_unreplaced else "")
                 + f"；全清单明显改善 {gc['improved']} 章、无变化 "
                   f"{gc['unchanged']} 章、变差 {gc['worse']} 章"
                   "（变差章不进导出包，建议不替换）"
                 + f"，已替换 {report['replaced_count']}/"
                   f"{report['total_changed']}。", "",
                 "用法：到番茄作家后台逐章打开对应章节，粘贴 chapters/ "
                 "里同章号 txt 的正文替换；替换完回系统发布预检页"
                 "改动清单勾选「已替换」。", ""]
        for r in rows:
            eff = r.get("effect") or {}
            eff_text = ""
            if eff.get("before_composite") is not None:
                eff_text = (f" · 复审综合 {eff['before_composite']}"
                            f"→{eff['after_composite']}")
            elif r.get("ai_risk_before") is not None:
                eff_text = (f" · AI味 {r['ai_risk_before']}"
                            f"→{r['ai_risk_after']}")
            lines.append(
                f"- 第{r['chapter_number']}章《{r['title']}》"
                f" 润色版 v{r['version_number']}"
                f" · {r['effect_grade_label']}"
                f"{' · 已发布需后台替换' if r['needs_platform_replace'] else ''}"
                f"{' · 已替换' if r['replaced'] else ''}{eff_text}")
        zf.writestr("改动清单.md", "\n".join(lines) + "\n")
        zf.writestr("manifest.json", json.dumps(
            {"project_id": project_id,
             "project_name": report["project_name"],
             "only_unreplaced": only_unreplaced,
             "include_unchanged": include_unchanged,
             "grade_counts": report["grade_counts"],
             "total_changed": report["total_changed"],
             "replaced_count": report["replaced_count"],
             "blocked_chapters": blocked_rows,
             "chapters": manifest}, ensure_ascii=False, indent=2))
    stamp = now().strftime("%Y%m%d%H%M")
    return buf.getvalue(), f"detemplate-changed-{stamp}.zip"
