"""番茄短故事模块：独立集合、五段式大纲、分段生成、三路审查、投稿包。

与长篇数据隔离：短故事存 short_stories / short_story_versions，不建
projects / chapters；任务复用 agent_tasks（task_type=write_short_story，
project_id 用 story id 做并发隔离，payload={story_id}）。
现有 14 个 Agent 足够，不新增角色：大纲用剧情规划（plot_plan）、正文用
主笔（chapter_draft）、返工用主笔（chapter_revise）、三路审查沿用
quality/originality/compliance_review、标题候选随大纲由总编/发布管理
口径生成；模型分配沿用现有 MODEL_TASK_TYPES 映射，不新增模型任务类型。
规则来源与时效见 docs/08-番茄短故事规则与用法.md（第三方来源，投稿前
以番茄官方公告为准）。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re

from . import checks, platform_precheck
from .agents import QUALITY_DIMS, log_agent_run, parse_plain_chapter, _strip_overlap
from .db import Database, DuplicateKeyError
from .attribution import attribution_from_result, merge_attributions, unknown_attribution
from .llm import LLMError, LLMJsonError, call_json, call_llm
from .production import (LeaseLost, TaskCancelled, TaskPaused, _det_id,
                         _originality_candidates, _pause_if_requested,
                         _refresh_task, _save_checkpoint, downgrade_passed_majors,
                         evaluate_originality, evaluate_quality,
                         select_best_candidate)
from .utils import (chapter_heading, count_cjk_words, new_id, normalize_paragraphs, now, safe_json_dumps,
                    serialize, shingle_hashes, split_paragraphs)

logger = logging.getLogger("novelfactory.short_story")

STATUSES = ("draft", "queued", "generating", "reviewing", "revising",
            "ready", "failed", "eliminated", "archived")
# eliminated=投稿质量淘汰/不建议投稿；archived=清理归档（默认列表不显示）
ACTIVE_STATUSES = ("queued", "generating", "reviewing", "revising")
SUBMISSION_STATUSES = ("not_submitted", "submitted", "signed", "rejected")
TARGET_TIERS = ("ultra_short", "mid_short")
# 档位只读短故事独立规则配置（活动口径，待官方确认），不套长篇门槛。
_SHORT_RULE = platform_precheck.SIGNING_RULES["short_story"]
TIER_RANGES = {k: tuple(v) for k, v in _SHORT_RULE["tier_ranges"].items()}
TIER_LABELS = {"ultra_short": "超短", "mid_short": "中短"}
DEFAULT_TARGET_WORDS = {"ultra_short": 12000, "mid_short": 40000}
SIGNING_MIN_WORDS = _SHORT_RULE["word_threshold"]
SUGGESTED_GENRES = ["女性成长", "年代言情", "脑洞", "玄幻仙侠", "宫斗宅斗",
                    "都市言情", "悬疑推理", "家庭伦理", "职场逆袭", "甜宠",
                    "虐恋", "重生复仇", "系统", "民俗怪谈", "其他"]
SEGMENT_NAMES = ["困境钩子", "矛盾升级", "秘密揭露/重大选择",
                 "冲突爆发/核心反转", "情绪兑现/收束"]
# 题材比例模板：前两段合计30%（解锁点落在前30%内），后段按题材调：
# 言情类情绪兑现占比高，脑洞/玄幻/悬疑反转爆发段占比高。
GENRE_PROPORTIONS = {
    "romance": [0.08, 0.22, 0.25, 0.20, 0.25],
    "brainhole": [0.10, 0.20, 0.25, 0.32, 0.13],
    "realistic": [0.10, 0.20, 0.28, 0.22, 0.20],
    "default": [0.10, 0.20, 0.30, 0.25, 0.15],
}
SEGMENT_PROPORTIONS = GENRE_PROPORTIONS["default"]


def genre_proportions(genre: str = "") -> list[float]:
    g = str(genre or "")
    if re.search(r"言情|甜宠|虐恋|年代|宫斗|宅斗|女性成长|婚恋", g):
        return list(GENRE_PROPORTIONS["romance"])
    if re.search(r"脑洞|玄幻|仙侠|系统|悬疑|推理|怪谈|重生|穿越|复仇", g):
        return list(GENRE_PROPORTIONS["brainhole"])
    if re.search(r"家庭|伦理|职场|都市|现实", g):
        return list(GENRE_PROPORTIONS["realistic"])
    return list(GENRE_PROPORTIONS["default"])


SEGMENT_GUIDES = [
    "困境钩子：开篇300-500字抛冲突是创作经验（非平台硬规则），带对白或疑问，不做背景铺陈",
    "矛盾升级：人物关系与核心冲突升级，前30%内落最强解锁点（身份/真相/能力/关系反转）",
    "秘密揭露/重大选择：揭露一层秘密，主角被迫做重大选择并付出代价",
    "冲突爆发/核心反转：对峙/摊牌/抉择，核心反转改变前文理解，主角主动行动",
    "情绪兑现/收束：情绪兑现、结尾反转/留白/回环呼应开篇，不做总结式收尾",
]
AVOID_RULES = ("避开校园暴力、过度灵异恐怖、犯罪细节描写；不水字数、"
               "不抄袭、不重复段落句式（可能取消激励）；短句短段、"
               "对白独立成段、段间空行；标题按人设+冲突+悬念设计。")


# ==================== 字数档位 ====================
def word_tier(actual_words: int, target_tier: str | None = None,
              target_words: int | None = None) -> dict:
    """实际字数档位判定（第三方来源整理，见 docs/08，投稿前以官方为准）。

    6000字是一般签约申请条件（发布审核通过后开放签约机会，不保证签约）；
    8000-24900/25000-80000 是千字万金第五期活动档位，非长期通用规则，
    保底需编辑评估、非自动获得。 <6000 不可标可投稿；6000-7999 达一般
    签约申请条件但未达活动超短下限；
    8000-24900 超短；24901-24999 两档之间（须调整字数）；
    25000-80000 中短；>80000 超档。档位按首次投稿字数定，提醒在
    warnings/checklist 中给出。
    """
    actual = max(0, int(actual_words or 0))
    warnings: list[str] = []
    ultra_lo, ultra_hi = TIER_RANGES["ultra_short"]
    mid_lo, mid_hi = TIER_RANGES["mid_short"]
    if actual < SIGNING_MIN_WORDS:
        tier, label, incentive, rng = "below_signing", "未达签约门槛", None, None
        warnings.append(f"实际 {actual} 字，未达一般签约申请约6000字完本条件，不可标可投稿；6000字只是一般签约申请条件（发布审核通过后开放签约机会，不保证签约）")
    elif actual < ultra_lo:
        tier, label, incentive, rng = ("signable_below_incentive",
                                       "达签约申请条件未达活动超短下限", None,
                                       (SIGNING_MIN_WORDS, ultra_lo - 1))
        warnings.append("已达一般签约申请约6000字条件（发布审核通过后开放签约机会，"
                        "不保证签约），但未达千字万金第五期超短活动档位下限8000字，"
                        "投稿前确认是否扩写到8000字以上")
    elif actual <= ultra_hi:
        tier, label, incentive, rng = "ultra_short", "超短", "ultra_short", TIER_RANGES["ultra_short"]
    elif actual < mid_lo:
        tier, label, incentive, rng = "between_tiers", "超短与中短之间", None, (ultra_hi + 1, mid_lo - 1)
        warnings.append("实际字数在超短上限24900与中短下限25000之间，"
                        "投稿前请删减到24900以内或扩写到25000以上")
    elif actual <= mid_hi:
        tier, label, incentive, rng = "mid_short", "中短", "mid_short", TIER_RANGES["mid_short"]
    else:
        tier, label, incentive, rng = "over_limit", "超过中短上限", None, None
        warnings.append("实际字数超过中短上限80000字，投稿前请压缩或改走长篇")
    matches = None
    over_tier = under_tier = False
    if target_tier in TARGET_TIERS:
        matches = incentive == target_tier
        lo_t, hi_t = TIER_RANGES[target_tier]
        over_tier = actual > hi_t
        under_tier = 0 < actual < lo_t
        if over_tier:
            warnings.append(
                f"目标档位为{TIER_LABELS[target_tier]}，实际 {actual} 字已超档"
                f"（{TIER_LABELS[target_tier]}上限 {hi_t} 字），投稿前须压缩到档位内；"
                "档位按首次投稿字数定，标签仍以目标档为准")
        elif not matches and actual >= SIGNING_MIN_WORDS:
            warnings.append(
                f"目标档位为{TIER_LABELS[target_tier]}，实际字数落入「{label}」，"
                "与目标不一致；档位按首次投稿字数定，投稿前确认字数")
    # 展示标签以目标档为准；实际超档单独标「超档」，不改成另一档标签
    target_label = TIER_LABELS.get(target_tier) if target_tier in TARGET_TIERS else None
    display_label = target_label or label
    badge_label = f"{display_label}·超档" if over_tier else display_label
    return {
        "actual_words": actual, "tier": tier, "label": label,
        "actual_label": label, "target_label": target_label,
        "display_label": display_label, "badge_label": badge_label,
        "over_tier": over_tier, "under_tier": under_tier,
        "incentive_tier": incentive,
        "can_submit": actual >= SIGNING_MIN_WORDS,
        "can_sign": actual >= SIGNING_MIN_WORDS,
        "signing_min_words": SIGNING_MIN_WORDS,
        "range": list(rng) if rng else None,
        "target_tier": target_tier, "target_words": target_words,
        "matches_target": matches, "warnings": warnings,
    }


def validate_target(target_tier: str, target_words: int) -> None:
    if target_tier not in TARGET_TIERS:
        raise ValueError("target_tier 只能是 ultra_short（超短）或 mid_short（中短）")
    lo, hi = TIER_RANGES[target_tier]
    if isinstance(target_words, bool) or not isinstance(target_words, int) \
            or not lo <= target_words <= hi:
        raise ValueError(
            f"{TIER_LABELS[target_tier]}目标字数须在 {lo}-{hi} 之间，"
            f"当前 {target_words}")


# ==================== 字数硬预算 ====================
# 分段目标±15% 为硬预算：超段先压缩重写该段、仍超则段落边界截断；
# 全篇硬上限 = min(目标×1.15, 目标档上限)，累计达上限停生成后续段收束，
# 不允许目标12000写到5万字再靠返工整篇重写越写越长。
SEGMENT_TOLERANCE_RATIO = 1.15
TOTAL_TOLERANCE_RATIO = 1.15


CHAPTER_TARGET_WORDS = 2500
CHAPTER_MAX_WORDS = 3000
# 章节标题行按计入投稿字数保守预留：每章「第N章 标题」约14字。
CHAPTER_HEADING_WORDS_ESTIMATE = 14


def chapter_heading_allowance(words: int) -> int:
    """按每章约2500字估算章节标题行字数（档位判定保守计入）。"""
    chapters = max(5, -(-max(0, int(words or 0)) // CHAPTER_TARGET_WORDS) + 2)
    return chapters * CHAPTER_HEADING_WORDS_ESTIMATE


def hard_word_cap(target_words: int, target_tier: str | None = None) -> int:
    """正文字数硬上限；贴档位上限时预留章节标题行字数，避免加标题超档。"""
    cap = int(round(int(target_words) * TOTAL_TOLERANCE_RATIO))
    if target_tier in TIER_RANGES:
        cap = min(cap, TIER_RANGES[target_tier][1]
                  - chapter_heading_allowance(target_words))
    return max(1000, cap)


def segment_hard_max(segment_target: int) -> int:
    return max(300, int(round(int(segment_target) * SEGMENT_TOLERANCE_RATIO)))


def over_tier_issue(actual_words: int, target_words: int,
                    target_tier: str | None = None) -> dict | None:
    """超档确定性 major（审查前拦截）：实际超过全篇硬上限即超档。"""
    cap = hard_word_cap(target_words, target_tier)
    if int(actual_words) <= cap:
        return None
    tier_label = TIER_LABELS.get(target_tier or "", "")
    return {
        "type": "超档", "category": "short_story", "severity": "major",
        "evidence": f"实际 {int(actual_words)} 字，超过目标{target_words}字"
                    f"{'（' + tier_label + '）' if tier_label else ''}"
                    f"硬上限 {cap} 字",
        "location": "全篇", "evidence_verified": True,
        "source": "deterministic",
        "suggestion": "先按段压缩到档位内再审查，不要整篇重写超长稿"}


def truncate_to_word_budget(text: str, max_words: int) -> tuple[str, bool]:
    """段落边界截断到字数预算内（末段超长时句界截断），保证不超预算。"""
    body = normalize_paragraphs(text or "")
    if count_cjk_words(body) <= max_words:
        return body, False
    paras = [p for p in body.split("\n\n") if p.strip()]
    kept: list[str] = []
    total = 0
    for para in paras:
        w = count_cjk_words(para)
        if total + w <= max_words:
            kept.append(para)
            total += w
            continue
        remain = max_words - total
        if remain >= 120:
            # 句界截断本段，保留收束句号
            sentences = re.split(r"(?<=[。！？…])", para)
            buf = ""
            for sent in sentences:
                if count_cjk_words(buf + sent) > remain:
                    break
                buf += sent
            if count_cjk_words(buf) >= 80:
                kept.append(buf.rstrip("，、；：") )
        break
    out = normalize_paragraphs("\n\n".join(kept)) if kept else ""
    if not out:
        # 单段无句界兜底：按字数硬切并补句号
        out = body[:max_words].rstrip("，、；：") + "。"
    if out and out[-1] not in "。！？…」”":
        out = out.rstrip("，、；：") + "。"
    return out, True


def review_chunk_count(text_words: int) -> int:
    """审查分片数随字数控制：每路最多3片，避免超长稿分片烧调用预算。"""
    approx_chars = int(text_words * 1.1)
    return max(1, min(3, -(-approx_chars // 16000)))


def estimate_call_budget(target_words: int, target_tier: str | None,
                         max_rework: int, call_limit: int) -> dict:
    """生成前调用预算预估：大纲1+分段5+每轮审查3路×分片+返工5段。

    预计超过单任务调用上限时先自动调低返工轮次；调到0轮仍超则
    feasible=False，调用方明确提示调高上限，不烧到上限才失败。
    """
    chunks = review_chunk_count(hard_word_cap(target_words, target_tier))
    review_calls = 3 * chunks
    base = 1 + 5  # 大纲 + 五段生成
    def total(rework: int) -> int:
        return base + (rework + 1) * review_calls + rework * 5
    effective = max(0, int(max_rework))
    adjusted = False
    if call_limit > 0:
        while effective > 0 and total(effective) > call_limit:
            effective -= 1
            adjusted = True
    est = total(effective)
    return {
        "estimated_calls": est, "call_limit": int(call_limit or 0),
        "review_chunks_per_leg": chunks, "review_calls_per_round": review_calls,
        "requested_rework_rounds": int(max_rework),
        "effective_rework_rounds": effective, "adjusted": adjusted,
        "feasible": call_limit <= 0 or est <= call_limit,
        "hard_word_cap": hard_word_cap(target_words, target_tier),
    }


# ==================== 五段式大纲归一化 ====================
def _rescale_words(weights: list[float], total: int) -> list[int]:
    """按权重把 total 分到各段，最大余数法保证段字数和恰等于目标。"""
    shares = []
    for w in weights:
        shares.append(min(0.45, max(0.05, float(w or 0))))
    s = sum(shares) or 1.0
    raw = [total * x / s for x in shares]
    out = [int(x) for x in raw]
    remain = total - sum(out)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - out[i], reverse=True)
    for i in order[:remain]:
        out[i] += 1
    return out


def normalize_outline(raw, target_words: int, premise: str = "",
                      core_conflict: str = "",
                      genre: str = "") -> tuple[list[dict], list[str]]:
    """把模型大纲归一化为恰好五段：段名/字数和/前30%解锁点确定性修正。

    返回 (outline, corrections)。模型段数不足时按五段式补齐（摘要取
    梗概与段位职责，不编造具体情节细节）；解锁点缺失或晚于前30%时
    提前到引入段并留痕 corrections。
    """
    corrections: list[str] = []
    items = []
    if isinstance(raw, dict):
        items = raw.get("outline") or raw.get("segments") or []
    elif isinstance(raw, list):
        items = raw
    items = [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    if len(items) != 5:
        corrections.append(f"大纲段数 {len(items)}，已按五段式补齐/截取为5段")
    items = items[:5]
    while len(items) < 5:
        items.append({})
    proportions = genre_proportions(genre)
    weights = []
    for i, seg in enumerate(items):
        try:
            w = float(seg.get("target_words") or 0)
        except (TypeError, ValueError):
            w = 0.0
        # 模型比例与题材模板各半混合：保留模型意图，又保证题材结构
        # （言情情绪兑现高、脑洞反转段高）与前两段合计约30%。
        model_share = w / target_words if w > 0 else proportions[i]
        weights.append(model_share * 0.5 + proportions[i] * 0.5)
    words = _rescale_words(weights, int(target_words))
    # 硬约束：前两段合计不得超过30%，否则解锁点必然晚于前30%
    if words[0] + words[1] > int(target_words) * 0.30:
        head = _rescale_words(weights[:2], int(round(target_words * 0.30)))
        tail = _rescale_words(weights[2:], int(target_words) - sum(head))
        words = head + tail
        corrections.append("前两段占比超过30%，已压缩至30%以保证解锁点位置")
    outline = []
    for i, seg in enumerate(items):
        outline.append({
            "index": i + 1,
            # 段名按五段式模板定版（困境钩子/矛盾升级/秘密揭露·重大选择/
            # 冲突爆发·核心反转/情绪兑现·收束），模型自拟段名不保留
            "name": SEGMENT_NAMES[i],
            # 读者可见章标题（投稿目录用），内部段名绝不作章标题
            "chapter_title": _derived_chapter_title(
                {**seg, "summary": seg.get("summary") or ""}, i),
            "target_words": words[i],
            "hook": str(seg.get("hook") or "").strip()[:300],
            "unlock_point": str(seg.get("unlock_point") or "").strip()[:300],
            "reversal": str(seg.get("reversal") or "").strip()[:300],
            "summary": str(seg.get("summary") or "").strip()[:800]
                       or f"{SEGMENT_GUIDES[i]}。梗概：{premise[:120]}",
        })
    if not outline[0]["hook"]:
        outline[0]["hook"] = (core_conflict or premise or "核心困境")[:120]
        corrections.append("困境钩子段未标注 hook，已用核心冲突/梗概补齐")
    # 解锁点须落在前30%（钩子+引入段结束于30%）
    acc, unlock_idx, unlock_end = 0, None, None
    for i, seg in enumerate(outline):
        acc += seg["target_words"]
        if seg["unlock_point"] and unlock_idx is None:
            unlock_idx, unlock_end = i, acc / target_words
    if unlock_idx is None or unlock_end > 0.30 + 1e-9:
        later = outline[unlock_idx]["unlock_point"] if unlock_idx is not None else ""
        outline[1]["unlock_point"] = later or (
            f"核心反转提前揭晓：{(core_conflict or premise or '主角处境发生实质变化')[:120]}")
        corrections.append(
            "解锁点缺失或晚于前30%，已提前到矛盾升级段（全文约30%处）")
    return outline, corrections


def validate_outline(outline: list[dict], target_words: int) -> list[str]:
    """大纲结构校验，返回问题列表（空=合格）。"""
    problems = []
    if not isinstance(outline, list) or len(outline) != 5:
        return ["大纲必须是五段"]
    total = sum(int(s.get("target_words") or 0) for s in outline)
    if abs(total - target_words) > max(100, target_words * 0.05):
        problems.append(f"段字数和 {total} 与目标 {target_words} 偏差过大")
    acc, unlock_end = 0, None
    for seg in outline:
        acc += int(seg.get("target_words") or 0)
        if str(seg.get("unlock_point") or "").strip() and unlock_end is None:
            unlock_end = acc / target_words if target_words else 1.0
        for field in ("name", "summary"):
            if not str(seg.get(field) or "").strip():
                problems.append(f"第{seg.get('index')}段缺 {field}")
    if unlock_end is None:
        problems.append("大纲未标注解锁点")
    elif unlock_end > 0.30 + 1e-9:
        problems.append(f"首个解锁点在约{unlock_end:.0%}处，晚于前30%")
    return problems


def normalize_setting_card(raw, story: dict) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    chars = []
    for c in (raw.get("characters") or [])[:8]:
        if isinstance(c, dict) and str(c.get("name") or "").strip():
            chars.append({
                "name": str(c["name"]).strip()[:30],
                "role": str(c.get("role") or "配角").strip()[:20],
                "identity": str(c.get("identity") or "").strip()[:120],
                "personality": str(c.get("personality") or "").strip()[:200],
                "motivation": str(c.get("motivation") or "").strip()[:200],
            })
        elif isinstance(c, str) and c.strip():
            chars.append({"name": c.strip()[:30], "role": "配角",
                          "identity": "", "personality": "", "motivation": ""})
    snap = story.get("topic_snapshot") or {}
    return {
        "characters": chars,
        "world": str(raw.get("world") or raw.get("world_background") or "").strip()[:800],
        "core_conflict": str(raw.get("core_conflict")
                             or snap.get("core_conflict") or "").strip()[:400],
        "ending_reversal": str(raw.get("ending_reversal") or "").strip()[:400],
        "theme": str(raw.get("theme") or "").strip()[:200],
    }


def split_text_by_outline(text: str, outline: list[dict]) -> list[str]:
    """按大纲段字数占比在段落边界切分正文（返工分段用），恰好五段。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n", (text or "").strip())
             if p.strip()]
    if not paras:
        return [""] * 5
    if len(paras) < 5:
        # 段落太少：按字符占比硬切，保证每段非空
        body = "\n\n".join(paras)
        total = max(1, len(body))
        cuts, acc = [], 0
        weights = [max(1, int(s.get("target_words") or 1)) for s in outline] \
            if outline else [1] * 5
        wsum = sum(weights)
        for w in weights[:-1]:
            acc += w
            cuts.append(int(total * acc / wsum))
        parts, prev = [], 0
        for cut in cuts + [total]:
            parts.append(body[prev:cut].strip())
            prev = cut
        return parts
    counts = [count_cjk_words(p) for p in paras]
    total = sum(counts) or 1
    weights = [max(1, int(s.get("target_words") or 1)) for s in outline] \
        if outline and len(outline) == 5 else [1] * 5
    wsum = sum(weights)
    bounds, acc = [], 0
    for w in weights[:-1]:
        acc += w
        bounds.append(total * acc / wsum)
    parts: list[list[str]] = [[] for _ in range(5)]
    seen = 0
    seg_idx = 0
    for para, cnt in zip(paras, counts):
        # 当前段已有内容且越过边界则进下一段；最后一段收尾全部
        while seg_idx < 4 and parts[seg_idx] and seen >= bounds[seg_idx]:
            seg_idx += 1
        parts[seg_idx].append(para)
        seen += cnt
    # 空段从相邻段借一段（段落数>=5 时保证非空）
    for i in range(5):
        if not parts[i]:
            for j in range(4, -1, -1):
                if len(parts[j]) > 1:
                    parts[i].append(parts[j].pop())
                    break
    return ["\n\n".join(p) for p in parts]


# ==================== 章节目录（番茄后台自动划分） ====================
# 格式与长篇发布一致：「第N章 标题」阿拉伯数字、标题单独一行、段间空行，
# 粘贴到番茄后台可自动划分章节目录。章标题是读者可见文案，禁止内部段名。
_INTERNAL_TITLE_WORDS = (
    "钩子段", "困境钩子", "矛盾升级", "秘密揭露", "重大选择",
    "冲突爆发", "核心反转", "情绪兑现", "收束段", "解锁点",
    "五段式", "大纲", "概要", "第1段", "第2段", "第3段", "第4段", "第5段")
_FALLBACK_CHAPTER_TITLES = ["风波骤起", "步步紧逼", "真相一角",
                            "正面交锋", "尘埃落定"]
_CHAPTER_HEADING_RE = re.compile(
    r"^第\s*([0-9]+|[一二三四五六七八九十百]+)\s*章(?:\s+|[:：、.．]\s*)?(.*?)\s*$")
_CN_NUMERALS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]


def clean_chapter_title(raw, fallback: str = "") -> str:
    """清洗读者可见章标题：去章号前缀/标点，内部词与超长句不采用。"""
    title = str(raw or "").strip().strip("《》「」『』\"'“”‘’ ")
    m = _CHAPTER_HEADING_RE.match(title)
    if m:
        title = (m.group(2) or "").strip()
    title = re.split(r"[。！？!?\n]", title)[0].strip(" ，、；：:·-—")
    if not title or len(title) > 24 or any(
            w in title for w in _INTERNAL_TITLE_WORDS):
        return fallback
    return title


def _derived_chapter_title(seg: dict, index: int) -> str:
    """存量大纲无章标题时从钩子/反转/概要首个短分句派生，派生不出用兜底。"""
    fallback = _FALLBACK_CHAPTER_TITLES[index % len(_FALLBACK_CHAPTER_TITLES)]
    for key in ("chapter_title", "title", "hook", "reversal", "summary"):
        raw = str((seg or {}).get(key) or "").strip()
        if not raw:
            continue
        clause = re.split(r"[，。；：、！？!?\n]", raw)[0].strip()
        title = clean_chapter_title(clause, "")
        # 概要常是整句叙述，只接受短分句作标题，避免目录像摘要
        if title and 2 <= len(title) <= 16:
            return title
    return fallback


def _split_paragraphs_to_chapters(paras: list[str]) -> list[list[str]]:
    """段落边界自然分章：每章约2500字、不超过约3000字（单段超长除外）。"""
    if not paras:
        return []
    total = sum(count_cjk_words(p) for p in paras)
    if total <= CHAPTER_MAX_WORDS:
        return [paras]
    n = max(2, -(-total // CHAPTER_MAX_WORDS))
    target = total / n
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_words = 0
    for para in paras:
        w = count_cjk_words(para)
        # 已达目标且剩余段落够分后续章节时切章；避免尾章过小
        if cur and cur_words >= target and len(chunks) < n - 1:
            chunks.append(cur)
            cur, cur_words = [], 0
        cur.append(para)
        cur_words += w
    if cur:
        chunks.append(cur)
    # 尾章过小（<800字）并入前一章，避免目录出现碎章
    if len(chunks) > 1 and sum(count_cjk_words(p) for p in chunks[-1]) < 800:
        chunks[-2].extend(chunks.pop())
    return chunks


def build_chapter_directory(story: dict, body: str) -> dict:
    """给短故事正文加章节目录（纯函数，存量稿投稿包生成时自动补）。

    五段式大纲对应五章起步，段内超约3000字再自然分章；已有章节标题行
    的正文保留原划分并统一为「第N章 标题」。返回 chapters 目录清单、
    copy_text（含标题行、段间空行）、正文/标题行/投稿总字数。
    标题行字数按计入投稿字数保守口径统计，档位判定用投稿总字数。
    """
    normalized = normalize_paragraphs(body or "")
    paras = split_paragraphs(normalized)
    story_title = str((story or {}).get("title") or "").strip()
    if paras and story_title and paras[0] == story_title:
        paras = paras[1:]  # 作品名在后台单独填，正文从第一章开始
    if not paras:
        return {"chapters": [], "copy_text": "", "body_words": 0,
                "heading_words": 0, "publish_words": 0}
    # 已有章节标题：保留原划分
    existing: list[tuple[str, list[str]]] = []
    cur_title, cur_paras = None, []
    for para in paras:
        m = _CHAPTER_HEADING_RE.match(para) if len(para) <= 40 else None
        if m:
            if cur_title is not None or cur_paras:
                existing.append((cur_title or "", cur_paras))
            cur_title = clean_chapter_title(m.group(2) or "", "")
            cur_paras = []
        else:
            cur_paras.append(para)
    if cur_title is not None or cur_paras:
        existing.append((cur_title or "", cur_paras))
    raw_chapters: list[tuple[str, list[str]]] = []
    if len([1 for t, ps in existing if ps]) >= 2 and existing[0][0]:
        for i, (title, ps) in enumerate(existing):
            if ps:
                raw_chapters.append((
                    title or _FALLBACK_CHAPTER_TITLES[
                        i % len(_FALLBACK_CHAPTER_TITLES)], ps))
    else:
        outline = [s for s in ((story or {}).get("outline") or [])
                   if isinstance(s, dict)]
        if len(outline) == 5:
            segment_texts = split_text_by_outline(
                "\n\n".join(paras), outline)
            for i, seg_text in enumerate(segment_texts):
                seg_paras = split_paragraphs(seg_text)
                if not seg_paras:
                    continue
                base = _derived_chapter_title(outline[i], i)
                chunks = _split_paragraphs_to_chapters(seg_paras)
                for j, chunk in enumerate(chunks):
                    title = base if j == 0 else (
                        f"{base}（{_CN_NUMERALS[j] if j < len(_CN_NUMERALS) else j + 1}）")
                    raw_chapters.append((title, chunk))
        else:
            chunks = _split_paragraphs_to_chapters(paras)
            for i, chunk in enumerate(chunks):
                raw_chapters.append((
                    _derived_chapter_title({}, i), chunk))
    chapters, blocks = [], []
    offset = 0
    for i, (title, ps) in enumerate(raw_chapters, start=1):
        heading = chapter_heading(i, title)
        text = "\n\n".join(ps)
        body_words = count_cjk_words(text)
        heading_words = count_cjk_words(heading)
        chapters.append({
            "number": i, "title": title, "heading": heading,
            "word_count": body_words, "heading_words": heading_words,
            "publish_words": body_words + heading_words,
            "start_word_offset": offset,
        })
        offset += body_words + heading_words
        blocks.append(f"{heading}\n\n{text}")
    copy_text = "\n\n".join(blocks) + "\n"
    return {
        "chapters": chapters,
        "copy_text": copy_text,
        "body_words": sum(c["word_count"] for c in chapters),
        "heading_words": sum(c["heading_words"] for c in chapters),
        "publish_words": count_cjk_words(copy_text),
    }


# ==================== 热点误建识别（同步信号） ====================
# 与 toutiao.is_hotspot_candidate / hotspot_title_type 同口径的同步版：
# 标题热点前缀、topic_snapshot 的头条信号。关联候选本身为热点时由
# 路由层查候选后以 hotspot_miscreated 参数覆盖（本函数看不到候选）。
_HOTSPOT_TITLE_RE = re.compile(
    r"^【(资讯解读|微头条观点|短故事素材|长篇题材)】")


def _snapshot_is_hotspot(snap) -> bool:
    if not isinstance(snap, dict) or not snap:
        return False
    if str(snap.get("toutiao_type") or "").strip():
        return True
    if str(snap.get("toutiao_dedupe_key") or "").strip():
        return True
    source = str(snap.get("source") or "")
    if "头条" in source or "热点" in source or "toutiao" in source.lower():
        return True
    if _HOTSPOT_TITLE_RE.match(str(snap.get("title") or "").strip()):
        return True
    evidence = snap.get("evidence")
    return bool(isinstance(evidence, dict)
                and str(evidence.get("event_title") or "").strip())


def is_hotspot_miscreated(story: dict) -> bool:
    """存量热点误建短故事（标题/选题快照信号）：只应迁移到头条，
    不再生成/返工续产。"""
    story = story or {}
    if _HOTSPOT_TITLE_RE.match(str(story.get("title") or "").strip()):
        return True
    return _snapshot_is_hotspot(story.get("topic_snapshot"))


# ==================== 投稿包 ====================
def build_submission_package(story: dict, content: str | None = None,
                             pass_score: float | None = None) -> dict:
    """投稿包（纯函数）：标题候选/简介/题材/标签/字数档位/复制文本/清单。

    checklist 为对象列表 {key,label,passed,detail}，另附 checklist_text
    字符串列表；tier 与 word_tier 同为档位 dict，另附 tier_key 字符串。
    """
    if pass_score is None:
        pass_score = SHORT_STORY_PASS_SCORE
    pass_score = float(pass_score)
    body = content if content is not None else (story.get("content") or "")
    # 章节目录：存量稿在此自动补「第N章 标题」，不重跑生成；
    # 标题行字数按计入投稿字数保守口径，档位判定用含标题总字数。
    directory = build_chapter_directory(story, body) if body else {
        "chapters": [], "copy_text": "", "body_words": 0,
        "heading_words": 0, "publish_words": 0}
    actual = directory["publish_words"] if body else int(
        story.get("actual_words") or 0)
    wt = word_tier(actual, story.get("target_tier"), story.get("target_words"))
    titles: list[str] = []
    for t in [story.get("title")] + list(story.get("title_candidates") or []):
        t = str(t or "").strip()
        if t and t not in titles:
            titles.append(t)
    warnings = list(wt["warnings"])
    if story.get("status") == "eliminated":
        diag = elimination_diagnosis(story, pass_score=pass_score)
        warnings.append("本稿已标记淘汰/不建议投稿"
                        + (f"：{'；'.join(diag)}" if diag else "")
                        + "。不能作为可投稿稿件；请改梗概/大纲后重新生成，"
                        "不要凑数投稿")
    elif story.get("status") != "ready":
        warnings.append(
            f"短故事当前状态为「{STATUS_LABELS.get(story.get('status'), '未完成')}」，"
            "未生成完成前投稿包仅供预览")
    if directory["chapters"]:
        warnings.append(
            f"正文已按章节目录划分 {len(directory['chapters'])} 章"
            "（「第N章 标题」单独一行，粘贴到番茄后台可自动划分目录）；"
            f"章节标题行 {directory['heading_words']} 字按计入投稿字数"
            "保守统计，档位判定与试读节点均以含标题总字数为准")
    warnings.append("字数档位为千字万金第五期活动口径（2026-11-21至2027-01-31），"
                    "非长期通用规则；保底80-500+/100-700+元/千字需编辑评估、"
                    "非自动获得，不要把最高档当预期收入")
    warnings.append("活动须在2027-01-31前完成签约（不只是投稿），"
                    "请预留评估约3-5个工作日与签约流程时间")
    quality = story.get("submission_quality") \
        if isinstance(story.get("submission_quality"), dict) else {}
    # 合规判定复用门禁并集（审查合规路/选优记录/淘汰原因/风险标记
    # 任一来源有合规未通过证据即阻断），不再只看投稿质量分里的
    # 结构化原因与风险标记两处窄口径。合规永不自动放行。
    assessment = _gate_assessment(story, pass_score=pass_score,
                                  content=str(body) if body else None)
    compliance_blocked = bool(assessment["compliance_blocked"])
    gate_hard = [i for i in checks.chapter_gate_issues(
        str(body or ""), str(story.get("title") or ""))
        if i.get("severity") in ("major", "critical")]
    deterministic_blocked = bool(gate_hard)
    gate_passed = bool(assessment["passed"]) and not deterministic_blocked
    blocking_reasons = list(assessment["blocking_reasons"])
    if deterministic_blocked:
        blocking_reasons = blocking_reasons + [
            f"{i['type']}：{i['evidence']}" for i in gate_hard]
        warnings.append("确定性门禁未通过（英文整句/金额尺度等硬伤）："
                        "投稿包已阻断，不提供可复制正文，改稿后重新生成")
    if compliance_blocked:
        warnings.append("合规未通过（平台红线）：投稿包已阻断，"
                        "不提供可复制正文；须改稿复审通过后重新生成")
    warnings.append(
        f"短故事投稿线为严格审核总分≥{pass_score:g}分"
        f"且关键维度不低于{KEY_DIMENSION_FLOOR:g}分、无致命/连续性严重问题/"
        "合规红线（与长篇85分放行口径不同，宁缺毋滥）")
    for r in quality.get("elimination_reasons") or []:
        label = r.get("label") if isinstance(r, dict) else str(r or "")
        if label:
            warnings.append(f"未达投稿线：{label}")
    recovery = story.get("elimination_recovery") or {}
    if recovery.get("note"):
        warnings.append(f"复核恢复：{recovery['note']}")
    if story.get("auto_selected"):
        warnings.append("本稿为返工上限自动选优稿，投稿前请人工通读确认")
    for flag in story.get("risk_flags") or []:
        warnings.append(str(flag))
    if story.get("typo_unresolved"):
        warnings.append(f"有 {len(story['typo_unresolved'])} 处错别字未能自动修正，"
                        "投稿前请人工校对")
    submitted_ver = story.get("submitted_version_number")
    if submitted_ver and story.get("current_version_number") \
            and int(submitted_ver) != int(story["current_version_number"]):
        warnings.append("当前版本与已投稿版本不一致，档位按首次投稿字数定，"
                        "改稿后请确认平台口径")
    checklist = [
        {"key": "word_count", "label": "完本字数达到一般签约申请约6000字条件（不保证签约）",
         "passed": actual >= SIGNING_MIN_WORDS,
         "detail": f"含章节标题共 {actual} 字（正文 {directory['body_words']} 字"
                   f"+标题行 {directory['heading_words']} 字）"},
        {"key": "chapter_directory", "label": "章节目录（第N章 标题，粘贴自动划分）",
         "passed": bool(directory["chapters"]),
         "detail": "；".join(c["heading"] for c in directory["chapters"][:8])
                   or "暂无正文"},
        {"key": "tier", "label": "字数落入目标活动档位（第五期，非长期通用）",
         "passed": bool(wt["matches_target"]),
         "detail": f"目标{TIER_LABELS.get(story.get('target_tier'), '')}，"
                   f"实际「{wt['label']}」"},
        {"key": "first_submission_tier", "label": "确认档位按首次投稿字数定",
         "passed": actual >= SIGNING_MIN_WORDS,
         "detail": "首次投稿前定稿字数，不要投稿后再靠改字数换档"},
        {"key": "title", "label": "标题候选（人设+冲突+悬念）",
         "passed": bool(titles), "detail": "；".join(titles[:3])},
        {"key": "synopsis", "label": "简介完整",
         "passed": bool(str(story.get("synopsis") or "").strip()),
         "detail": str(story.get("synopsis") or "")[:80]},
        {"key": "genre_tags", "label": "题材与标签已填",
         "passed": bool(story.get("genre")),
         "detail": f"{story.get('genre') or ''} / {'、'.join(story.get('tags') or [])}"},
        {"key": "ready", "label": "正文生成完成且投稿门禁全过（可投稿）",
         "passed": story.get("status") == "ready" and gate_passed,
         "detail": ("已生成且门禁全过" if story.get("status") == "ready"
                    and gate_passed else
                    f"当前状态「{STATUS_LABELS.get(story.get('status'), '未完成')}」"
                    + (f"；阻断原因：{'；'.join(blocking_reasons)}"
                       if blocking_reasons else ""))},
        {"key": "entry", "label": "投稿入口与评估周期（官方为准）",
         "passed": True,
         "detail": "番茄作家助手App「作品-短故事」或邮件投稿，评估约3-5个工作日；"
                   "规则为第三方来源整理，投稿前以官方公告为准"},
        {"key": "activity_deadline", "label": "2027-01-31前完成签约（非仅投稿）",
         "passed": story.get("submission_status") in ("submitted", "signed"),
         "detail": "千字万金第五期活动须在截止前完成签约，保底需编辑评估、"
                   "非自动获得，不把最高档当预期收入"},
        {"key": "compliance", "label": "合规审查通过（平台红线，未过阻断投稿包）",
         "passed": not compliance_blocked,
         "detail": "合规未通过，投稿包阻断" if compliance_blocked
                   else "无合规红线记录"},
        {"key": "quality_score",
         "label": f"投稿门禁全过（投稿线{pass_score:g}分，长篇85分口径不适用）",
         "passed": gate_passed,
         "detail": (f"投稿质量分 {assessment['score']}，"
                    f"严格审核总分 {assessment['review_total']}，"
                    f"投稿线 {pass_score:g}，"
                    f"关键维度下限 {KEY_DIMENSION_FLOOR:g}"
                    + (f"；阻断原因：{'；'.join(blocking_reasons)}"
                       if blocking_reasons else ""))
                   if assessment["score"] is not None
                   or assessment["review_total"] is not None
                   else "尚未生成审查，暂无投稿质量分"},
    ]
    # 平台预检（短故事独立规则，不套长篇完结/注水门槛）：
    # AI味/开篇钩子，非绿灯明确提示别浪费投稿机会
    platform = platform_precheck.signing_readiness(
        [{"chapter_number": 1, "content": body}] if body else [],
        signing_mode="short_story")
    checklist.append(
        {"key": "platform_precheck", "label": "平台预检（AI味/开篇钩子，不承诺过审）",
         "passed": platform["level"] == "green",
         "detail": f"{platform['label']}（{platform['score']}分）：{platform['advice']}"})
    checklist.append(
        {"key": "ai_declaration", "label": "AI生成声明（法规要求，投稿时如实声明）",
         "passed": False,
         "detail": "《人工智能生成合成内容标识办法》要求发布AI生成内容主动声明"
                   "并使用平台标识功能，不得隐匿标识；投稿时在番茄后台确认声明后"
                   "此项由作者完成，系统不代填"})
    if platform["level"] != "green" and body:
        warnings.append("平台预检非绿灯：" + platform["advice"] + "；"
                        + "；".join(f["detail"] for f in platform["fixes"][:2]))
    trial_node = compute_trial_reading_node(
        directory["copy_text"], story.get("outline")) if body else None
    metrics_in = story.get("submission_metrics") or {}
    _rev = metrics_in.get("revenue") if metrics_in.get("revenue") is not None \
        else metrics_in.get("income", metrics_in.get("earnings"))
    review_metrics = {
        "reads": metrics_in.get("reads"),
        "signed": metrics_in.get("signed"),
        "income": _rev,
        "revenue": _rev,
        "updated_at": metrics_in.get("updated_at"),
        "note": metrics_in.get("note") or "",
    }
    return {
        "story_id": story.get("_id") or story.get("id"),
        "titles": titles,
        "title": story.get("title") or "",
        "subtitle": story.get("subtitle") or "",
        "synopsis": story.get("synopsis") or "",
        "genre": story.get("genre") or "",
        "tags": list(story.get("tags") or []),
        "actual_words": actual,
        "body_words": directory["body_words"],
        "chapter_heading_words": directory["heading_words"],
        "publish_words": actual,
        "word_count_note": "章节标题行字数按计入投稿字数保守统计；"
                           "档位判定与试读节点以含标题总字数为准",
        "chapters": directory["chapters"],
        "chapter_directory": directory["chapters"],
        "target_tier": story.get("target_tier"),
        "target_words": story.get("target_words"),
        # tier_key 以目标档为准（实际落入档位另记 actual_tier_key）
        "tier": wt, "tier_key": story.get("target_tier") or wt["tier"],
        "actual_tier_key": wt["tier"], "word_tier": wt,
        "status": story.get("status"),
        "submission_status": story.get("submission_status") or "not_submitted",
        "compliance_blocked": compliance_blocked,
        "deterministic_blocked": deterministic_blocked,
        "gate_passed": gate_passed,
        "blocking_reasons": blocking_reasons,
        "blocking_reason": "；".join(blocking_reasons),
        "copy_text": "" if (compliance_blocked or deterministic_blocked)
        else directory["copy_text"],
        "checklist": checklist,
        "trial_reading_node": trial_node,
        "review_metrics": review_metrics,
        "metrics": review_metrics,
        "submission_quality": story.get("submission_quality"),
        "pass_score": pass_score,
        "meta_attribution": story.get("outline_attribution"),
        "model_attribution": story.get("outline_attribution"),
        "checklist_text": [
            f"{'✓' if c['passed'] else '✗'} {c['label']}：{c['detail']}"
            for c in checklist],
        "warnings": warnings,
        "platform_precheck": platform,
    }


def serialize_story(story: dict, *, detail: bool = False,
                    task: dict | None = None,
                    versions: list[dict] | None = None,
                    pass_score: float | None = None,
                    hotspot_miscreated: bool | None = None) -> dict:
    """短故事对外序列化：列表不带正文，详情带正文/大纲/版本/审查/投稿包。"""
    doc = dict(story)
    if not detail:
        doc.pop("content", None)
        doc.pop("reviews", None)
        doc.pop("submission_package", None)
        doc.pop("topic_snapshot", None)
    out = serialize(doc)
    out["word_tier"] = word_tier(out.get("actual_words") or 0,
                                 out.get("target_tier"),
                                 out.get("target_words"))
    out.setdefault("subtitle", "")
    out.setdefault("tags", [])
    out.setdefault("progress", {"stage": out.get("status"), "percent": 0})
    out.setdefault("stage", (out.get("progress") or {}).get("stage")
                   or out.get("status"))
    out["status_label"] = STATUS_LABELS.get(out.get("status"), "未完成")
    out["submission_status_label"] = SUBMISSION_STATUS_LABELS.get(
        out.get("submission_status"), "未投稿")
    out["stage_label"] = STAGE_LABELS.get(out.get("stage"), "")
    _metrics = out.get("submission_metrics")
    if isinstance(_metrics, dict):
        _rev = _metrics.get("revenue") if _metrics.get("revenue") is not None \
            else _metrics.get("income", _metrics.get("earnings"))
        _metrics = {**_metrics, "revenue": _rev, "income": _rev}
        out["submission_metrics"] = _metrics
    out["metrics"] = _metrics
    if pass_score is None:
        pass_score = SHORT_STORY_PASS_SCORE
    pass_score = float(pass_score)
    out["pass_score"] = pass_score  # 现行配置投稿线，前端不读存量旧线
    _assessment = _gate_assessment(story, pass_score=pass_score)
    out["elimination_diagnosis"] = elimination_diagnosis(
        story, pass_score=pass_score, _assessment=_assessment)
    out["elimination_reason"] = "；".join(out["elimination_diagnosis"])
    if out.get("status") in ("eliminated", "failed"):
        out["blocking_reasons"] = list(out["elimination_diagnosis"])
    elif out.get("status") == "ready":
        out["blocking_reasons"] = list(_assessment["blocking_reasons"])
    else:
        out["blocking_reasons"] = []
    out["blocking_reason"] = "；".join(out["blocking_reasons"])
    out["gate_passed"] = bool(_assessment["passed"])
    out["compliance_blocked"] = bool(_assessment["compliance_blocked"])
    out["review_total"] = _assessment["review_total"]
    # 状态已生成但门禁未过时不标「可投稿」，避免误导投稿
    if out.get("status") == "ready" and not out["gate_passed"]:
        out["status_label"] = "已生成待复核"
        if out.get("stage") in ("ready", "submission_package"):
            out["stage_label"] = "已生成待复核"
    hotspot = is_hotspot_miscreated(story) \
        if hotspot_miscreated is None else bool(hotspot_miscreated)
    out["is_hotspot_miscreated"] = hotspot
    out["hotspot_miscreated_reason"] = (
        "新闻热点误建短故事，请迁移到头条模块写微头条/文章，不再续产"
        if hotspot else "")
    # 与一键返工接口同口径：淘汰/失败、有正文（正文或版本正文）、
    # 非热点误建才可返工
    out["can_rework"] = bool(
        out.get("status") in ("eliminated", "failed") and not hotspot
        and (str(story.get("content") or "").strip()
             or (story.get("actual_words") or 0) > 0
             or story.get("current_version_id")))
    if detail:
        out.setdefault("outline", None)
        out.setdefault("setting_card", None)
        out.setdefault("title_candidates", [])
        out["reviews"] = [normalize_review_entry(r)
                          for r in out.get("reviews") or []
                          if isinstance(r, dict)]
        out["versions"] = versions or []
        out["submission_package"] = build_submission_package(
            story, pass_score=pass_score)
        out["task"] = serialize(task) if task else None
    return out


# ==================== 投稿质量分 / 多指标选优 / 严格门禁 ====================
# Qin 定版：短故事投稿线 88 分（独立常量/设置 short_story_pass_score，
# 默认88），与长篇 quality_pass_score=85 明确区分、互不影响。
# 原90线卡在模型分数上限附近（89.9差0.1淘汰），审稿分虚高又波动，
# 故降到88；贴线区（>=86且<88）返工耗尽后自动多润色一轮选优，
# 润色后达88进投稿包，仍不达再淘汰留痕；<86正常返工耗尽淘汰。
# 进投稿包 ready 须同时满足：严格审核总分（审查总分与投稿质量分）>=88、
# 无 critical、无连续性 major、无合规红线、关键维度（开篇钩子/解锁/
# 冲突/反转/结局兑现）不低于下限80、字数落档、试读节点合规。
SHORT_STORY_PASS_SCORE = 88.0
NEAR_LINE_POLISH_FLOOR = 86.0  # 贴线润色区下限（投稿线88时为86-88）
SUBMISSION_SCORE_LINE = SHORT_STORY_PASS_SCORE  # 兼容旧命名
KEY_DIMENSION_FLOOR = 80.0
KEY_DIMENSIONS = ("hook", "unlock", "conflict", "reversal", "ending")
DIMENSION_LABELS = {
    "hook": "开篇钩子", "unlock": "30%解锁点", "conflict": "冲突清晰度",
    "reversal": "反转合理性", "ending": "结局情绪兑现",
    "continuity": "连续性", "water": "重复注水", "typo": "错别字",
    "compliance": "合规", "tier": "字数档位",
}
STATUS_LABELS = {
    "draft": "草稿", "queued": "排队中", "generating": "生成中",
    "reviewing": "严格审核中", "revising": "返工中", "ready": "可投稿",
    "failed": "失败", "eliminated": "已淘汰/不建议投稿",
}
SUBMISSION_STATUS_LABELS = {
    "not_submitted": "未投稿", "submitted": "已投稿",
    "signed": "已签约", "rejected": "已拒稿",
}
STAGE_LABELS = {
    "topic_selection": "市场选题", "tier_decision": "档位决策",
    "outline": "策划大纲", "generating": "分段生成",
    "reviewing": "严格审核", "revising": "返工",
    "proofreading": "校对", "submission_package": "投稿包",
    "submitted": "人工投稿回填", "data_review": "数据复盘",
    "ready": "可投稿", "failed": "失败", "eliminated": "已淘汰",
    "draft": "草稿", "queued": "排队中",
}


def _clamp100(v: float) -> float:
    return round(max(0.0, min(100.0, float(v))), 1)


def _evidenced(issue: dict) -> bool:
    """防误杀：evidence_verified=false 的 major/critical 不作淘汰依据。"""
    return issue.get("evidence_verified") is not False


def evaluate_submission_gate(metrics: dict, *,
                             pass_score: float = SHORT_STORY_PASS_SCORE,
                             dimension_floor: float = KEY_DIMENSION_FLOOR) -> dict:
    """投稿门禁纯函数：总分>=pass_score(88) + 关键维度>=下限(80) +
    无硬项淘汰原因，才 passed。89.9/88分达标进、87分贴线润色、
    关键维度低于下限不进、连续性major不进（硬项在 elimination_reasons）。"""
    score = float(metrics.get("score", metrics.get("submission_score") or 0))
    review_total = float(metrics.get("review_total") or 0)
    dims = metrics.get("dimensions") or {}
    reasons = [dict(r) for r in metrics.get("elimination_reasons") or []]
    codes = {r.get("code") for r in reasons}
    if score < pass_score and "score_below_line" not in codes:
        reasons.append({"code": "score_below_line", "dimension": "score",
                        "label": f"投稿质量分 {score} 低于投稿线 {pass_score}",
                        "severity": "major", "evidence": f"score={score}"})
    if review_total and review_total < pass_score \
            and "review_total_below_line" not in codes:
        reasons.append({
            "code": "review_total_below_line", "dimension": "score",
            "label": f"严格审核总分 {review_total} 低于投稿线 {pass_score}",
            "severity": "major", "evidence": f"review_total={review_total}"})
    for key in KEY_DIMENSIONS:
        value = dims.get(key)
        if isinstance(value, (int, float)) and value < dimension_floor \
                and f"dimension_floor_{key}" not in codes:
            reasons.append({
                "code": f"dimension_floor_{key}", "dimension": key,
                "label": f"关键维度「{DIMENSION_LABELS[key]}」{value} "
                         f"低于下限 {dimension_floor}",
                "severity": "major", "evidence": f"{key}={value}"})
    return {"passed": not reasons, "score": score,
            "review_total": review_total, "pass_score": float(pass_score),
            "dimension_floor": float(dimension_floor),
            "elimination_reasons": reasons}


def is_near_line_polish(metrics: dict,
                        pass_score: float = SHORT_STORY_PASS_SCORE) -> bool:
    """贴线区判定：分数在[86,88)且只有分数未达线、无硬伤才多润色一轮。

    关键维度<80、critical、连续性major、合规/原创/档位/试读等硬项
    存在时不走贴线润色，仍按严格审核返工/淘汰。
    """
    if not metrics or metrics.get("passed_submission_line"):
        return False
    floor = min(NEAR_LINE_POLISH_FLOOR, float(pass_score) - 2.0)
    scores = [float(metrics.get(k) or 0)
              for k in ("score", "review_total")]
    if min(scores) < floor or min(scores) >= float(pass_score):
        return False
    codes = {r.get("code") for r in metrics.get("elimination_reasons") or []}
    return codes <= {"score_below_line", "review_total_below_line"}


def compute_quality_metrics(text: str, outline: list[dict] | None,
                            scores: dict | None,
                            det_issues: list[dict] | None, *,
                            all_issues: list[dict] | None = None,
                            originality_issues: list[dict] | None = None,
                            violations: list[dict] | None = None,
                            target_tier: str | None = None,
                            target_words: int | None = None,
                            compliance_passed: bool = True,
                            originality_passed: bool = True,
                            pass_score: float = SHORT_STORY_PASS_SCORE) -> dict:
    """严格审核多指标合成（确定性+LLM双轨，证据验真后计硬项）。

    dimensions: hook/unlock/conflict/reversal/ending/continuity/water/
    typo/compliance/tier。投稿质量分 = 审查总分40% + 十维度加权60%；
    门禁另要求审查总分与投稿质量分均>=88（见 evaluate_submission_gate）。
    """
    body = (text or "").strip()
    scores = scores or {}
    det = det_issues or []
    issues = all_issues if all_issues is not None else det
    o_issues = originality_issues or []
    viols = violations or []

    def dim(key, default=70.0):
        try:
            v = float(scores.get(key, default))
        except (TypeError, ValueError):
            v = default
        return _clamp100(v)

    def det_major(kind):
        return any(i.get("type") == kind and i.get("severity") == "major"
                   for i in det)

    opening = body[:300]
    hook_cats = sum([
        bool(checks._SHORT_HOOK_CONFLICT.search(opening)),
        bool(re.search(r"[？?]", opening)),
        bool(re.search(r"“[^”]{2,}”|「[^」]{2,}」", opening))])
    hook = _clamp100(30 + hook_cats * 14 + dim("readability") * 0.28
                     - (30 if det_major("开篇钩子") else 0))
    segs = [s for s in (outline or []) if isinstance(s, dict)]
    has_unlock = any(str(s.get("unlock_point") or "").strip() for s in segs)
    has_reversal = any(str(s.get("reversal") or "").strip() for s in segs)
    front = body[:max(300, int(len(body) * 0.30))]
    unlock_signal = bool(checks._SHORT_UNLOCK.search(front))
    unlock = _clamp100(35 + (25 if has_unlock else 0)
                       + (25 if unlock_signal else 0)
                       + dim("plot_advance") * 0.15
                       - (30 if det_major("解锁点") else 0))
    conflict = _clamp100(dim("plot_advance") * 0.6
                         + dim("coherence") * 0.25
                         + (15 if has_unlock else 0)
                         - (15 if det_major("解锁点") else 0))
    reversal = _clamp100(dim("plot_advance") * 0.55
                         + dim("coherence") * 0.25
                         + (10 if has_reversal else 0)
                         + (10 if unlock_signal else 0)
                         - (15 if det_major("解锁点") else 0))
    ending_text = body[-800:]
    ending = _clamp100(dim("readability") * 0.45 + dim("character") * 0.3
                       + (25 if checks._SHORT_ENDING.search(ending_text) else 0)
                       - (30 if det_major("结尾反转") else 0))
    continuity_majors = [i for i in issues
                         if i.get("severity") == "major" and _evidenced(i)
                         and checks.is_continuity_issue(i)]
    continuity = _clamp100(100 - len(continuity_majors) * 35
                           - sum(1 for i in issues
                                 if i.get("severity") == "critical"
                                 and _evidenced(i)) * 40)
    water = 100.0
    for i in det + o_issues:
        if i.get("type") in ("重复表达", "短故事库重复", "短故事相似",
                             "与长篇章节相似", "短故事局部相似",
                             "与长篇章节局部相似"):
            water -= 18 if i.get("severity") == "major" else 6
        elif i.get("type") == "注水":
            water -= 20 if i.get("severity") == "major" else 8
        elif i.get("type") == "章节结构" and i.get("severity") == "major":
            water -= 10
        elif i.get("type") == "对话占比":
            water -= 5
    water = _clamp100(water)
    typo_count = sum(1 for i in issues if checks.is_typo_issue(i))
    typo = _clamp100(100 - typo_count * 8)
    compliance_hard = [v for v in viols
                       if v.get("severity") in ("critical", "major")
                       and _evidenced(v)]
    compliance = 100.0 if compliance_passed and not compliance_hard else \
        _clamp100(60 - len(compliance_hard) * 20)
    # 档位口径与投稿包一致：含章节标题行总字数（保守计入）
    _directory = build_chapter_directory({"outline": outline}, body) \
        if body else {"publish_words": 0, "copy_text": ""}
    actual = _directory["publish_words"] or count_cjk_words(body)
    wt = word_tier(actual, target_tier, target_words)
    if wt["matches_target"]:
        tier = 100.0
    elif wt["tier"] == "signable_below_incentive":
        tier = 60.0
    elif wt["tier"] == "between_tiers":
        tier = 40.0
    elif wt["tier"] in ("below_signing", "over_limit"):
        tier = 0.0
    elif wt["incentive_tier"]:
        tier = 50.0  # 落入另一活动档位，与目标不一致
    else:
        tier = 70.0
    dimensions = {"hook": hook, "unlock": unlock, "conflict": conflict,
                  "reversal": reversal, "ending": ending,
                  "continuity": continuity, "water": water, "typo": typo,
                  "compliance": compliance, "tier": tier}
    weights = {"hook": 15, "unlock": 15, "conflict": 10, "reversal": 15,
               "ending": 15, "continuity": 10, "water": 5, "typo": 5,
               "compliance": 5, "tier": 5}
    dim_weighted = sum(dimensions[k] * weights[k] for k in weights) / 100
    review_total = _clamp100(
        sum(dim(k) for k, _ in QUALITY_DIMS) / len(QUALITY_DIMS)) \
        if scores else 0.0
    score = _clamp100(review_total * 0.40 + dim_weighted * 0.60)
    # 硬项淘汰原因（结构化；证据不足 major 不计，防误杀）
    reasons: list[dict] = []

    def reason(code, dimension, label, evidence=""):
        reasons.append({"code": code, "dimension": dimension,
                        "label": label, "severity": "major",
                        "evidence": str(evidence)[:160]})

    for i in issues + o_issues + viols:
        if i.get("severity") == "critical" and _evidenced(i):
            reason("critical_issue", "continuity",
                   f"存在 critical 问题：{i.get('type') or '未分类'}",
                   i.get("evidence") or "")
            break
    if continuity_majors:
        reason("continuity_major", "continuity",
               f"存在 {len(continuity_majors)} 条连续性 major（阻断投稿）",
               continuity_majors[0].get("evidence") or "")
    if compliance_hard or not compliance_passed:
        reason("compliance_redline", "compliance",
               "合规红线未通过（有证据 major/critical 或合规判定不通过）",
               (compliance_hard[0].get("evidence") if compliance_hard else ""))
    if not originality_passed:
        reason("originality_failed", "water",
               "原创性审查未通过（重复/相似硬伤）")
    for kind, code, dimension in (
            ("开篇钩子", "hook_missing", "hook"),
            ("解锁点", "unlock_missing", "unlock"),
            ("结尾反转", "ending_missing", "ending"),
            ("注水", "water_major", "water"),
            ("英文混入", "english_mixed", "water"),
            ("首行重复标题", "title_repeated", "water"),
            ("金额尺度异常", "amount_scale", "water"),
            ("标题金融词扎堆", "title_finance_pileup", "water"),
            ("对白过载", "dialogue_overload", "water")):
        hit = next((i for i in det if i.get("type") == kind
                    and i.get("severity") == "major"), None)
        if hit:
            reason(code, dimension, f"{kind}确定性检查未通过",
                   hit.get("evidence") or "")
    if wt["tier"] in ("below_signing", "over_limit", "between_tiers") \
            or (target_tier and wt["matches_target"] is False):
        reason("tier_mismatch", "tier",
               f"字数档位不达标：实际{actual}字落入「{wt['label']}」"
               + (f"，目标{TIER_LABELS.get(target_tier, '')}"
                  if target_tier else ""),
               ";".join(wt["warnings"]))
    trial = compute_trial_reading_node(
        _directory["copy_text"] or body, outline) if body else None
    if body and actual >= SIGNING_MIN_WORDS and trial is None:
        reason("trial_node_invalid", "unlock",
               "试读节点不合规：无法在前30%之后、结尾之前取到段落边界")
    metrics = {
        "score": score, "submission_score": score,
        "review_total": review_total,
        "pass_score": float(pass_score),
        "submission_line": float(pass_score),
        "dimension_floor": KEY_DIMENSION_FLOOR,
        "dimensions": dimensions,
        # 兼容旧指标命名（选优记录/前端旧字段）
        "opening_attraction": hook, "conflict_clarity": conflict,
        "reversal_rationality": reversal, "ending_payoff": ending,
        "repetition_water": water,
        "elimination_reasons": reasons,
    }
    gate = evaluate_submission_gate(metrics, pass_score=pass_score)
    metrics["passed"] = gate["passed"]
    metrics["passed_submission_line"] = gate["passed"]
    metrics["elimination_reasons"] = gate["elimination_reasons"]
    metrics["gate"] = gate
    return metrics


def normalize_review_entry(entry: dict) -> dict:
    """审查记录顶层结构化字段补齐（新记录落库与存量记录展示共用）。

    历史记录只有嵌套 quality/originality/compliance/metrics，前端读顶层
    score/issues 读不到，表现为未通过却无分数无问题清单。此处从嵌套
    字段推导 total_score/submission_score/pass_score/dimensions/issues/
    failure_reasons/summary，未通过时 failure_reasons 保证非空可解释。
    """
    out = dict(entry or {})
    quality = out.get("quality") or {}
    originality = out.get("originality") or {}
    compliance = out.get("compliance") or {}
    metrics = out.get("metrics") or out.get("submission_quality") or {}

    def _num(*vals):
        for v in vals:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v)
        return None

    total = _num(out.get("total_score"), out.get("score"),
                 quality.get("total"), metrics.get("review_total"))
    submission = _num(out.get("submission_score"),
                      metrics.get("submission_score"), metrics.get("score"))
    pass_score = _num(out.get("pass_score"), metrics.get("pass_score"),
                      metrics.get("submission_line")) \
        or SHORT_STORY_PASS_SCORE
    floor = _num(out.get("dimension_floor"),
                 metrics.get("dimension_floor")) or KEY_DIMENSION_FLOOR
    dimensions = out.get("dimensions") or metrics.get("dimensions") or {}
    if total is not None:
        out["total_score"] = total
        out.setdefault("score", total)
    if submission is not None:
        out["submission_score"] = submission
    out["pass_score"] = pass_score
    out["dimension_floor"] = floor
    out["dimensions"] = dimensions
    out["quality_scores"] = out.get("quality_scores") \
        or quality.get("scores") or {}
    out["summary"] = out.get("summary") or quality.get("summary") or ""

    issues = out.get("issues")
    if not issues:
        issues = []
        for src in (quality.get("issues"), originality.get("issues"),
                    compliance.get("violations"),
                    out.get("deterministic_issues")):
            for issue in src or []:
                if isinstance(issue, dict):
                    issues.append(issue)
        # quality.issues 已含确定性问题合并结果，去重防重复展示
        seen, deduped = set(), []
        for issue in issues:
            key = (issue.get("type"), issue.get("severity"),
                   str(issue.get("evidence") or "")[:80])
            if key in seen:
                continue
            seen.add(key)
            deduped.append(issue)
        issues = deduped
    out["issues"] = issues

    passed = out.get("passed")
    reasons: list[str] = []
    for r in out.get("failure_reasons") or []:
        label = r.get("label") if isinstance(r, dict) else str(r)
        if label and label not in reasons:
            reasons.append(label)
    if passed is False:
        for r in metrics.get("elimination_reasons") or []:
            label = r.get("label") if isinstance(r, dict) else str(r)
            if label and label not in reasons:
                reasons.append(label)
        if total is not None and total < pass_score and not any(
                "严格审核总分" in x for x in reasons):
            reasons.append(f"严格审核总分 {total:g} 低于投稿线 {pass_score:g}")
        if submission is not None and submission < pass_score and not any(
                "投稿质量分" in x for x in reasons):
            reasons.append(
                f"投稿质量分 {submission:g} 低于投稿线 {pass_score:g}")
        for key in KEY_DIMENSIONS:
            value = dimensions.get(key)
            if isinstance(value, (int, float)) and value < floor \
                    and not any(DIMENSION_LABELS[key] in x for x in reasons):
                reasons.append(
                    f"关键维度「{DIMENSION_LABELS[key]}」{value:g} "
                    f"低于下限 {floor:g}")
        cont = quality.get("continuity_major_count") or 0
        if cont and not any("连续性" in x for x in reasons):
            reasons.append(f"存在 {cont} 条连续性 major（阻断投稿）")
        if quality.get("passed") is False and not any(
                "质量审查" in x for x in reasons):
            reasons.append("质量审查未通过")
        if originality.get("passed") is False and not any(
                "原创" in x for x in reasons):
            reasons.append("原创性审查未通过（重复/相似硬伤）")
        if compliance.get("passed") is False and not any(
                "合规" in x for x in reasons):
            reasons.append("合规审查未通过（红线或风险高）")
        for err in out.get("errors") or []:
            if str(err) not in reasons:
                reasons.append(str(err))
        blocking = [i for i in issues
                    if i.get("severity") in ("critical", "major")
                    and i.get("evidence_verified") is not False]
        if blocking and not reasons:
            reasons.append(
                f"存在 {len(blocking)} 条严重/致命问题，详见问题清单")
        if not reasons:
            reasons.append(
                "本轮未通过严格审核（旧记录未保存具体原因，"
                "请结合分数与问题清单查看）")
    out["failure_reasons"] = reasons
    for leg, agent, tt in (("quality", "quality_reviewer", "quality_review"),
                           ("originality", "originality_reviewer", "originality_review"),
                           ("compliance", "compliance_reviewer", "compliance_review")):
        sub = dict(out.get(leg) or {})
        if not (sub.get("model_attribution") or {}).get("model_name"):
            sub["model_attribution"] = unknown_attribution(agent=agent, task_type=tt)
        out[leg] = sub
    out["model_attributions"] = {
        leg: (out.get(leg) or {}).get("model_attribution")
        for leg in ("quality", "originality", "compliance")}
    return out


# ==================== 试读节点 ====================
def compute_trial_reading_node(content: str,
                              outline: list[dict] | None = None) -> dict | None:
    """推荐试读节点：落在解锁/反转之前，位置约束硬性保证。

    - 不在前30%段落内（word_offset 占比 >30%）；
    - 不在最后一段之后（paragraph_index < 总段数，试读后仍有正文）；
    - 优先停在35%-65%之间首个强反转信号段落之前，制造付费/完读悬念；
      无信号时取最接近全文40%的段落边界。
    paragraph_index 为试读结束段的序号（1起，含该段）。
    """
    paras = [p.strip() for p in re.split(r"\n\s*\n", (content or "").strip())
             if p.strip()]
    if len(paras) < 3:
        return None
    counts = [count_cjk_words(p) for p in paras]
    total = sum(counts)
    if total < 1000:
        return None
    cum, acc = [], 0
    for c in counts:
        acc += c
        cum.append(acc)
    # 候选结束段：占比>30% 且不是最后一段
    candidates = [i for i in range(len(paras) - 1)
                  if cum[i] / total > 0.30
                  and not (len(paras[i]) <= 40
                           and _CHAPTER_HEADING_RE.match(paras[i]))]
    if not candidates:
        return None
    chosen, reason = None, ""
    for i in candidates:
        pct = cum[i] / total
        if pct < 0.35:
            continue
        if pct > 0.65:
            break
        nxt = paras[i + 1] if i + 1 < len(paras) else ""
        if len(nxt) <= 40 and _CHAPTER_HEADING_RE.match(nxt):
            nxt = paras[i + 2] if i + 2 < len(paras) else ""
        if checks._SHORT_UNLOCK.search(nxt) or \
                re.search(r"突然|忽然|竟然|没想到|原来|真相|秘密|摊牌|揭穿", nxt):
            chosen = i
            reason = "停在下一段解锁/反转揭晓之前，保留悬念引导继续阅读"
            break
    if chosen is None:
        chosen = min(candidates, key=lambda i: abs(cum[i] / total - 0.40))
        reason = "取全文约40%段落边界为试读节点，已过前30%解锁区、未到结尾"
    return {
        "word_offset": cum[chosen],
        "percent": round(cum[chosen] / total * 100, 1),
        "paragraph_index": chosen + 1,
        "paragraph_total": len(paras),
        "excerpt": paras[chosen][-80:],
        "reason": reason,
    }


# ==================== 存量淘汰/失败稿复核恢复与状态自愈 ====================
# 投稿线 90→88 后存量稿状态残留、以及审查数据散落多处（89.8 分显示
# 达标仍已淘汰）时，用已落库审查数据按当前投稿线重新判定：不调用
# 模型、不重跑生成。数据源取并集：submission_quality、elimination、
# auto_selected.metrics、与 current_version 匹配的 reviews[] 的
# metrics/submission_quality（版本未知取最新一条）；分数/维度多源
# 取低保守。合规/critical/连续性/原创/关键维度<80/任一分数<88
# 仍硬阻断，不恢复。
_SCORE_REASON_CODES = {"score_below_line", "review_total_below_line"}
# 档位/试读/关键维度下限可由现存正文与维度分确定性重算，不沿用旧结论；
# 其余淘汰原因（含未知 code）一律按硬项保留，fail-closed。
_RECOMPUTED_REASON_CODES = {"tier_mismatch", "trial_node_invalid"}
# 确定性原因按现正文重算：不再命中则剔除（旧结论可能对应旧稿/旧大纲）
_DETERMINISTIC_REASON_CODES = {
    "hook_missing": "开篇钩子", "unlock_missing": "解锁点",
    "ending_missing": "结尾反转", "water_major": "注水",
    "english_mixed": "英文混入", "title_repeated": "首行重复标题",
    "amount_scale": "金额尺度异常", "title_finance_pileup": "标题金融词扎堆",
    "dialogue_overload": "对白过载",
}
_HARD_FLAG_KEYWORDS = ("critical", "连续性 major", "合规未通过",
                       "合规红线", "原创性未通过", "原创未通过")
_DIMENSION_ALIASES = {"hook": "opening_attraction",
                      "conflict": "conflict_clarity",
                      "reversal": "reversal_rationality",
                      "ending": "ending_payoff",
                      "water": "repetition_water"}


def _num_or_none(v) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _min_num(*vals) -> float | None:
    nums = [n for n in (_num_or_none(v) for v in vals) if n is not None]
    return min(nums) if nums else None  # 多来源不一致取低，保守不放行


def _classify_reason_text(text: str) -> tuple[str, str, str]:
    """字符串淘汰原因分类：(类别, code, dimension)。

    类别 score/dimension/tier/trial/generic 为可重判类（剔除后按现行
    线与现正文重算）；deterministic 按现正文重算；hard/unknown 保留
    阻断（fail-closed，未知原因不放行）。
    """
    t = str(text or "")
    # 硬伤优先于分数/维度/档位等可重判类：合并字符串里只要含合规/
    # 致命/连续性/原创硬伤，整条按硬伤保留阻断，不被分数类吞掉
    if "合规" in t or "红线" in t:
        return "hard", "compliance_redline", "compliance"
    if "critical" in t.lower() or "致命" in t:
        return "hard", "critical_issue", "continuity"
    if "连续性" in t:
        return "hard", "continuity_major", "continuity"
    if "原创" in t or "抄袭" in t:
        return "hard", "originality_failed", "water"
    if re.search(r"投稿质量分|严格审核总分|低于投稿线|未达投稿线|"
                 r"score_below_line|review_total_below_line|"
                 r"质量分[^，。；]*未达标", t):
        return "score", "score_below_line", "score"
    if "关键维度" in t or "dimension_floor" in t:
        return "dimension", "dimension_floor", "score"
    if re.search(r"字数档位|落入「|tier_mismatch|未达.*签约.*字数|"
                 r"低于签约字数|超过.*字数上限|超档", t):
        return "tier", "tier_mismatch", "tier"
    if "试读节点" in t or "trial_node" in t:
        return "trial", "trial_node_invalid", "unlock"
    if "开篇钩子" in t or "hook_missing" in t:
        return "deterministic", "hook_missing", "hook"
    if "解锁点" in t or "unlock_missing" in t:
        return "deterministic", "unlock_missing", "unlock"
    if "结尾反转" in t or "ending_missing" in t:
        return "deterministic", "ending_missing", "ending"
    if "注水" in t or "water_major" in t:
        return "deterministic", "water_major", "water"
    if "质量审查未通过" in t:
        # 通用结论：具体阻断由分数/维度/计数重判，不单独阻断
        return "generic", "quality_review_failed", "score"
    return "unknown", "unknown_reason", "score"


def _normalize_reason(raw) -> dict | None:
    """淘汰原因归一化：dict 原样保留 code；字符串按关键词分类。

    dict 缺 code 时按 label 文本分类；结构损坏（非 dict 非字符串）
    按未知原因保留阻断，fail-closed。
    """
    if isinstance(raw, dict):
        code = str(raw.get("code") or "").strip()
        label = str(raw.get("label") or "").strip()
        # code 与 label 同时看：code 是分数类但 label 写明合规/致命/
        # 连续性硬伤时按硬伤保留，不被分数类重判吞掉
        if label:
            _cat, _code, _dim = _classify_reason_text(label)
            if _cat == "hard" and code not in (
                    "compliance_redline", "critical_issue",
                    "continuity_major", "originality_failed"):
                return {"code": _code,
                        "dimension": raw.get("dimension") or _dim,
                        "label": label,
                        "severity": raw.get("severity") or "major",
                        "evidence": str(raw.get("evidence") or "")[:160],
                        "_category": "hard"}
        if code in _SCORE_REASON_CODES:
            category = "score"
        elif code.startswith("dimension_floor_"):
            category = "dimension"
        elif code in _RECOMPUTED_REASON_CODES:
            category = "tier" if code == "tier_mismatch" else "trial"
        elif code in _DETERMINISTIC_REASON_CODES:
            category = "deterministic"
        elif code:
            category = "hard"
        elif label:
            category, code, dim = _classify_reason_text(label)
            return {"code": code, "dimension": raw.get("dimension") or dim,
                    "label": label, "severity": raw.get("severity") or "major",
                    "evidence": str(raw.get("evidence") or "")[:160],
                    "_category": category}
        else:
            return {"code": "unknown_reason", "dimension": "score",
                    "label": "淘汰原因记录不完整，无法确认无硬伤",
                    "severity": "major", "evidence": "",
                    "_category": "unknown"}
        return {"code": code,
                "dimension": raw.get("dimension") or "score",
                "label": label or code,
                "severity": raw.get("severity") or "major",
                "evidence": str(raw.get("evidence") or "")[:160],
                "_category": category}
    text = str(raw or "").strip()
    if not text:
        return None
    category, code, dim = _classify_reason_text(text)
    return {"code": code, "dimension": dim, "label": text,
            "severity": "major", "evidence": text[:160],
            "_category": category}


def _selected_review(story: dict) -> tuple[dict | None, bool]:
    """选与当前版本匹配的审查记录：(记录, 是否明确匹配当前版本)。

    有明确匹配取最新一条匹配；当前版本未知或记录版本未知时取最新
    一条（版本未知）；记录版本与当前版本明确不一致时不取。
    """
    reviews = [r for r in story.get("reviews") or []
               if isinstance(r, dict)]
    if not reviews:
        return None, False
    current_ver = story.get("current_version_number")
    current_ver = int(current_ver) if _num_or_none(current_ver) else None
    if current_ver:
        matching = [r for r in reviews
                    if _num_or_none(r.get("version_number")) == current_ver]
        if matching:
            return matching[-1], True
        unknown = [r for r in reviews
                   if _num_or_none(r.get("version_number")) is None]
        if unknown:
            return unknown[-1], False
        return None, False
    return reviews[-1], False


def _gate_sources(story: dict) -> dict:
    """门禁数据源并集：submission_quality / elimination /
    auto_selected.metrics / 匹配版本 reviews 的 metrics。

    elimination/auto_selected 版本与当前版本不一致且有明确匹配当前
    版本的审查记录时，旧版本两处数据剔除不用；无匹配记录时保留
    数据供诊断但标记 stale 阻断恢复（fail-closed）。
    """
    sq = story.get("submission_quality") \
        if isinstance(story.get("submission_quality"), dict) else {}
    _elim_raw = story.get("elimination")
    if isinstance(_elim_raw, dict):
        elim = _elim_raw
    elif isinstance(_elim_raw, (str, list)) and _elim_raw:
        # 存量淘汰记录可能是字符串/列表：同样解析，含合规必须阻断
        elim = {"reasons": [_elim_raw] if isinstance(_elim_raw, str)
                else list(_elim_raw)}
    else:
        elim = {}
    auto = story.get("auto_selected") \
        if isinstance(story.get("auto_selected"), dict) else {}
    auto_metrics = auto.get("metrics") \
        if isinstance(auto.get("metrics"), dict) else {}
    review, explicit_match = _selected_review(story)
    current_ver = story.get("current_version_number")
    current_ver = int(current_ver) if _num_or_none(current_ver) else None

    def _stale(doc: dict) -> bool:
        ver = _num_or_none(doc.get("version_number"))
        return bool(ver is not None and current_ver is not None
                    and int(ver) != current_ver)

    elim_stale, auto_stale = _stale(elim), _stale(auto)
    stale_block = (elim_stale or auto_stale) and not explicit_match
    drop_elim = elim_stale and explicit_match
    drop_auto = auto_stale and explicit_match
    metrics_dicts: list[dict] = []
    if sq:
        metrics_dicts.append(sq)
    if elim and not drop_elim:
        metrics_dicts.append(elim)
    if auto_metrics and not drop_auto:
        metrics_dicts.append(auto_metrics)
    review_metrics: list[dict] = []
    if review:
        for key in ("metrics", "submission_quality"):
            if isinstance(review.get(key), dict) and review[key]:
                review_metrics.append(review[key])
        metrics_dicts.extend(review_metrics)
    raw_reasons: list = []
    for doc in metrics_dicts:
        for key in ("elimination_reasons", "reasons"):
            value = doc.get(key)
            if isinstance(value, list):
                raw_reasons.extend(value)
            elif value:
                raw_reasons.append(value)
    if auto and not drop_auto:
        for key in ("elimination_reasons", "reasons"):
            value = auto.get(key)
            if isinstance(value, list):
                raw_reasons.extend(value)
            elif value:
                raw_reasons.append(value)
    return {
        "sq": sq, "elim": elim, "auto": auto,
        "auto_metrics": auto_metrics, "review": review,
        "explicit_match": explicit_match, "metrics_dicts": metrics_dicts,
        "raw_reasons": raw_reasons, "stale_block": stale_block,
        "drop_auto": drop_auto, "current_ver": current_ver,
    }


def _deterministic_still_hits(story: dict, content: str) -> set[str]:
    """确定性原因按现正文重算，返回仍命中的 code 集合。"""
    hits: set[str] = set()
    issues = checks.short_story_checks(
        content, story.get("outline"), int(story.get("target_words") or 0))
    try:
        heur = checks.quality_heuristics(
            content, word_count_min=0, word_count_max=0,
            title=str(story.get("title") or ""))
        issues = issues + list(heur.get("issues") or [])
    except Exception:  # 确定性重算失败不放行旧原因之外的项
        logger.exception("quality_heuristics 重算失败")
    type_to_code = {v: k for k, v in _DETERMINISTIC_REASON_CODES.items()}
    for issue in issues:
        if isinstance(issue, dict) and issue.get("severity") == "major" \
                and issue.get("type") in type_to_code:
            hits.add(type_to_code[issue["type"]])
    return hits


def _gate_assessment(story: dict,
                     pass_score: float = SHORT_STORY_PASS_SCORE,
                     content: str | None = None,
                     require_content: bool = False) -> dict:
    """投稿门禁并集评估（纯函数）：分数/维度多源取低，硬伤保留，
    分数类/维度类/档位/试读/确定性原因按现行线与现正文重判。

    content 为 None 时取 story.content；列表序列化正文被剔除时用
    actual_words 核档位、试读/确定性旧原因保留阻断（无法重算）。
    require_content=True（恢复判定）时无正文不通过。
    """
    story = story or {}
    src = _gate_sources(story)
    body = content if content is not None else (story.get("content") or "")
    body = str(body or "")
    has_content = bool(body.strip())
    # 分数多源取低保守
    score_vals, review_vals = [], []
    for doc in src["metrics_dicts"]:
        score_vals.extend([doc.get("score"), doc.get("submission_score")])
        review_vals.append(doc.get("review_total"))
    if src["auto"] and not src["drop_auto"]:
        review_vals.append(src["auto"].get("total"))
    review = src["review"] or {}
    score_vals.append(review.get("submission_score"))
    review_vals.extend([review.get("total_score"),
                        (review.get("quality") or {}).get("total")
                        if isinstance(review.get("quality"), dict) else None])
    score = _min_num(*score_vals)
    review_total = _min_num(*review_vals)
    dimensions: dict = {}
    for doc in src["metrics_dicts"]:
        dims = doc.get("dimensions")
        if isinstance(dims, dict):
            for k, v in dims.items():
                n = _num_or_none(v)
                if n is not None:
                    dimensions[k] = min(dimensions[k], n) \
                        if k in dimensions else n
        for key, alias in _DIMENSION_ALIASES.items():
            n = _num_or_none(doc.get(alias))
            if n is not None:
                dimensions[key] = min(dimensions[key], n) \
                    if key in dimensions else n
    if isinstance(review.get("dimensions"), dict):
        for k, v in review["dimensions"].items():
            n = _num_or_none(v)
            if n is not None:
                dimensions[k] = min(dimensions[k], n) \
                    if k in dimensions else n
    # 淘汰原因归一化去重（同 code 只留一条，unknown 按文案区分）
    normalized: list[dict] = []
    seen: set = set()
    structured_present = False
    for raw in src["raw_reasons"]:
        if isinstance(raw, dict):
            structured_present = True
        item = _normalize_reason(raw)
        if not item:
            continue
        key = (item["code"], item["label"]) \
            if item["code"] == "unknown_reason" else (item["code"],)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(item)
    kept: list[dict] = []
    det_codes = {r["code"] for r in normalized
                 if r["_category"] == "deterministic"}
    # 存量无旧确定性原因也无条件重算：新门禁（英文整句等）对存量稿生效
    det_hits = _deterministic_still_hits(story, body) \
        if has_content else set(det_codes)
    for item in normalized:
        category = item["_category"]
        if category in ("score", "dimension", "generic"):
            continue  # 按现行投稿线/维度分重判，旧结论不沿用
        if category in ("tier", "trial"):
            continue  # 下方按现正文/字数重算后决定是否阻断
        if category == "deterministic" and item["code"] not in det_hits:
            continue  # 现正文重算不再命中，旧确定性原因剔除
        kept.append({k: v for k, v in item.items() if k != "_category"})
    kept_codes = {r["code"] for r in kept}
    for code in sorted(det_hits - kept_codes):
        kept.append({"code": code, "dimension": "water",
                     "label": f"{_DETERMINISTIC_REASON_CODES.get(code, code)}"
                              "确定性检查未通过（存量重算命中）",
                     "severity": "major", "evidence": ""})
        kept_codes.add(code)
    # 计数与分路审查硬信号（与淘汰原因互为兜底，任一处有即阻断）
    auto = {} if src["drop_auto"] else src["auto"]
    critical_count = int(_num_or_none(auto.get("critical_count")) or 0)
    continuity_count = int(
        _num_or_none(auto.get("continuity_major_count")) or 0)
    quality_leg = review.get("quality") \
        if isinstance(review.get("quality"), dict) else {}
    continuity_count = max(
        continuity_count,
        int(_num_or_none(quality_leg.get("continuity_major_count")) or 0))
    if critical_count > 0 and "critical_issue" not in kept_codes:
        kept.append({"code": "critical_issue", "dimension": "continuity",
                     "label": "存在 critical 问题（选优记录）",
                     "severity": "major", "evidence": ""})
        kept_codes.add("critical_issue")
    if continuity_count > 0 and "continuity_major" not in kept_codes:
        kept.append({"code": "continuity_major", "dimension": "continuity",
                     "label": f"存在 {continuity_count} 条连续性 major"
                              "（阻断投稿）",
                     "severity": "major", "evidence": ""})
        kept_codes.add("continuity_major")
    for leg, code, label in (
            ("compliance", "compliance_redline", "合规审查未通过（红线）"),
            ("originality", "originality_failed",
             "原创性审查未通过（重复/相似硬伤）")):
        leg_doc = review.get(leg) if isinstance(review.get(leg), dict) \
            else {}
        # 合规证据任一来源存在即阻断：审查合规路、选优记录、
        # 任一指标记录的合规结论
        metrics_leg_failed = any(
            doc.get(f"{leg}_passed") is False
            or (isinstance(doc.get(leg), dict)
                and doc[leg].get("passed") is False)
            for doc in src["metrics_dicts"])
        if (leg_doc.get("passed") is False
                or auto.get(f"{leg}_passed") is False
                or metrics_leg_failed) \
                and code not in kept_codes:
            kept.append({"code": code,
                         "dimension": "compliance" if leg == "compliance"
                         else "water",
                         "label": label, "severity": "major",
                         "evidence": ""})
            kept_codes.add(code)
    # risk_flags 硬伤标记：合规标记任一来源存在即阻断（合规永不
    # 自动放行，不因结构化原因齐全就当残留清除）；其余硬伤标记在
    # 结构化原因齐全、无硬项、计数为0时视为残留不阻断，无结构化
    # 原因时仍阻断（fail-closed）
    _all_flags = [str(f) for f in story.get("risk_flags") or []] + \
        [str(f) for f in (auto.get("risk_flags") or [])]
    compliance_flags = [f for f in _all_flags
                        if "合规未通过" in f or "合规红线" in f]
    if compliance_flags and "compliance_redline" not in kept_codes:
        kept.append({"code": "compliance_redline",
                     "dimension": "compliance",
                     "label": f"合规未通过（风险标记）：{compliance_flags[0]}",
                     "severity": "major",
                     "evidence": compliance_flags[0][:160]})
        kept_codes.add("compliance_redline")
    hard_flags = [f for f in _all_flags
                  if f not in compliance_flags
                  and any(k in f for k in _HARD_FLAG_KEYWORDS)]
    if hard_flags and not (structured_present and not kept
                           and critical_count == 0
                           and continuity_count == 0):
        kept.append({"code": "risk_flag_hard", "dimension": "compliance",
                     "label": f"风险标记含硬伤：{hard_flags[0]}",
                     "severity": "major",
                     "evidence": hard_flags[0][:160]})
        kept_codes.add("risk_flag_hard")
    # 字数档位/试读节点按现正文重算；无正文时用 actual_words 核档位，
    # 试读旧原因无法重算则保留阻断
    publish_words = None
    directory = None
    if has_content:
        directory = build_chapter_directory(story, body)
        publish_words = directory["publish_words"]
    elif story.get("actual_words"):
        publish_words = int(story["actual_words"])
    tier_block = None
    if publish_words is not None:
        wt = word_tier(publish_words, story.get("target_tier"),
                       story.get("target_words"))
        if wt["tier"] in ("below_signing", "over_limit", "between_tiers") \
                or (story.get("target_tier")
                    and wt["matches_target"] is False):
            tier_block = {
                "code": "tier_mismatch", "dimension": "tier",
                "label": f"字数档位不达标：实际{publish_words}字落入"
                         f"「{wt['label']}」"
                         + (f"，目标{TIER_LABELS.get(story.get('target_tier'), '')}"
                            if story.get("target_tier") else ""),
                "severity": "major",
                "evidence": ";".join(wt["warnings"])}
    elif any(r["_category"] == "tier" for r in normalized):
        tier_block = next(
            {k: v for k, v in r.items() if k != "_category"}
            for r in normalized if r["_category"] == "tier")
    if tier_block and "tier_mismatch" not in kept_codes:
        kept.append(tier_block)
        kept_codes.add("tier_mismatch")
    trial_block = None
    if has_content and publish_words is not None \
            and publish_words >= SIGNING_MIN_WORDS and \
            compute_trial_reading_node(directory["copy_text"],
                                       story.get("outline")) is None:
        trial_block = {
            "code": "trial_node_invalid", "dimension": "unlock",
            "label": "试读节点不合规：无法在前30%之后、结尾之前取到段落边界",
            "severity": "major", "evidence": ""}
    elif not has_content and any(r["_category"] == "trial"
                                 for r in normalized):
        trial_block = next(
            {k: v for k, v in r.items() if k != "_category"}
            for r in normalized if r["_category"] == "trial")
    if trial_block and "trial_node_invalid" not in kept_codes:
        kept.append(trial_block)
        kept_codes.add("trial_node_invalid")
    # 阻断原因文案：分数/维度按现行线重判 + 硬项 + 版本/数据缺失
    blocking: list[str] = []

    def add(text: str):
        text = str(text or "").strip()
        if text and text not in blocking:
            blocking.append(text)

    if score is not None and score < pass_score:
        add(f"投稿质量分{score:g}低于投稿线{pass_score:g}")
    if review_total is not None and review_total < pass_score:
        add(f"严格审核总分{review_total:g}低于投稿线{pass_score:g}")
    for key in KEY_DIMENSIONS:
        if key in dimensions and dimensions[key] < KEY_DIMENSION_FLOOR:
            add(f"关键维度「{DIMENSION_LABELS.get(key, key)}」"
                f"{dimensions[key]:g}分，低于下限{KEY_DIMENSION_FLOOR:g}分")
    for item in kept:
        add(item.get("label") or item.get("code") or "")
    missing: list[str] = []
    if score is None or review_total is None:
        missing.append("审稿分数")
    if any(k not in dimensions for k in KEY_DIMENSIONS):
        missing.append("关键维度分")
    if require_content and not has_content:
        missing.append("正文")
    elif not has_content and not story.get("actual_words"):
        missing.append("正文")
    if src["stale_block"]:
        add("审查数据对应旧版本，与当前版本不一致，无法复核恢复，"
            "请一键返工或重新生成")
    # 审查结论为未通过但没保存任何原因：无法确认无硬伤（含合规），
    # 不自动恢复/放行（fail-closed）
    _passed_false = any(
        doc.get("passed") is False
        or doc.get("passed_submission_line") is False
        for doc in src["metrics_dicts"]) or (
        auto.get("submission_passed") is False)
    if _passed_false and not src["raw_reasons"] and not kept:
        add("审查结论为未通过且未保存具体原因，无法确认无硬伤，"
            "请一键返工或重新生成")
    if missing:
        add(f"审查数据不完整（缺{'、'.join(missing)}），"
            "无法确认无硬伤复核恢复，请一键返工或重新生成")
    gate_passed = not blocking and score is not None \
        and review_total is not None \
        and all(k in dimensions for k in KEY_DIMENSIONS) \
        and not src["stale_block"] and not missing
    old_pass = None
    for doc in src["metrics_dicts"]:
        old_pass = _num_or_none(doc.get("pass_score")) \
            or _num_or_none(doc.get("submission_line"))
        if old_pass:
            break
    base_metrics = src["sq"] or src["auto_metrics"] or next(
        (d for d in src["metrics_dicts"] if d is not src["elim"]), {})
    return {
        "passed": gate_passed, "score": score,
        "review_total": review_total, "dimensions": dimensions,
        "kept_reasons": kept, "normalized_reasons": normalized,
        "blocking_reasons": blocking, "missing": missing,
        "stale_block": src["stale_block"],
        "structured_present": structured_present,
        "critical_count": critical_count,
        "continuity_major_count": continuity_count,
        "hard_flags": hard_flags,
        "compliance_blocked": "compliance_redline" in kept_codes,
        "old_pass_score": old_pass,
        "base_metrics": base_metrics, "sources": src,
        "publish_words": publish_words, "has_content": has_content,
    }


def gate_assessment(story: dict,
                    pass_score: float = SHORT_STORY_PASS_SCORE,
                    content: str | None = None,
                    require_content: bool = False) -> dict:
    """投稿门禁并集评估（路由层用）：与恢复/返工/投稿包同一口径。"""
    return _gate_assessment(story, pass_score=float(pass_score),
                            content=content,
                            require_content=require_content)


def reevaluate_eliminated_story(
        story: dict,
        pass_score: float = SHORT_STORY_PASS_SCORE,
        content: str | None = None) -> dict | None:
    """存量 eliminated/failed 稿按当前投稿线复核（纯函数）。

    通过返回 {metrics, recovery, risk_flags, content, assessment}，
    不通过/数据不足返回 None，调用方保持原状。content 可传版本正文
    （story.content 为空时由调用方从 short_story_versions 取）。
    口径与 evaluate_submission_gate 一致：投稿质量分与严格审核总分
    均>=投稿线、关键维度>=80、无硬项、字数落档、试读节点合规。
    """
    if not story or story.get("status") not in ("eliminated", "failed"):
        return None
    body = content if content is not None else (story.get("content") or "")
    if not str(body or "").strip():
        return None  # 无正文无法核字数档位/试读节点，不恢复
    assessment = _gate_assessment(story, pass_score=float(pass_score),
                                  content=str(body), require_content=True)
    if not assessment["passed"]:
        return None
    score = assessment["score"]
    review_total = assessment["review_total"]
    gate = evaluate_submission_gate(
        {"score": score, "review_total": review_total,
         "dimensions": assessment["dimensions"],
         "elimination_reasons": []},
        pass_score=float(pass_score))
    metrics = {**assessment["base_metrics"], "score": score,
               "submission_score": score, "review_total": review_total,
               "pass_score": float(pass_score),
               "submission_line": float(pass_score),
               "dimension_floor": KEY_DIMENSION_FLOOR,
               "dimensions": assessment["dimensions"],
               "elimination_reasons": [], "passed": True,
               "passed_submission_line": True, "gate": gate}
    previous_status = story.get("status")
    old_pass = assessment["old_pass_score"]
    elim = assessment["sources"]["elim"]
    if previous_status == "failed":
        note = (f"原状态为生成失败"
                + (f"（{story.get('error')}）" if story.get("error") else "")
                + f"，按现投稿线{float(pass_score):g}分复核投稿质量分"
                  f"{score:g}/严格审核总分{review_total:g}达标且无硬伤，"
                  "恢复可投稿")
    elif old_pass:
        note = (f"原投稿线{old_pass:g}分时投稿质量分{score:g}/严格审核"
                f"总分{review_total:g}被标记淘汰；现投稿线"
                f"{float(pass_score):g}分复核达标且无硬伤，恢复可投稿")
    else:
        note = (f"按现投稿线{float(pass_score):g}分复核达标且无硬伤，"
                "恢复可投稿")
    recovery = {
        "recovered_at": now(),
        "reason": "状态不一致自愈：按已落库审查数据复核恢复（未重新生成、"
                  "未调用模型）",
        "previous_status": previous_status,
        "previous_error": story.get("error"),
        "previous_pass_score": old_pass,
        "pass_score": float(pass_score),
        "score": score, "review_total": review_total,
        "version_number": story.get("current_version_number"),
        "previous_elimination": elim or None,
        "note": note,
    }
    # 旧投稿线未达标标记与已确认残留的硬伤标记清除；其余标记保留
    risk_flags = [f for f in story.get("risk_flags") or []
                  if "未达标自动放行" not in str(f)
                  and "低于投稿线" not in str(f)
                  and not any(k in str(f) for k in _HARD_FLAG_KEYWORDS)]
    return {"metrics": metrics, "recovery": recovery,
            "risk_flags": risk_flags, "content": str(body),
            "assessment": assessment}


async def fetch_version_content(db: Database, story: dict) -> dict | None:
    """正文只在版本里时取版本文档：按 current_version_id、再按
    current_version_number、最后取最新版本。"""
    story_id = story.get("_id")
    version_id = story.get("current_version_id")
    if version_id:
        doc = await db.col("short_story_versions").find_one(
            {"_id": version_id})
        if doc and doc.get("story_id") in (None, story_id) \
                and str(doc.get("content") or "").strip():
            return doc
    version_number = _num_or_none(story.get("current_version_number"))
    if version_number:
        doc = await db.col("short_story_versions").find_one(
            {"story_id": story_id,
             "version_number": int(version_number)})
        if doc and str(doc.get("content") or "").strip():
            return doc
    if version_id or version_number:
        # 已指定当前版本但该版本无正文：不拿其他版本正文冒充当前稿
        return None
    doc = await db.col("short_story_versions").find_one(
        {"story_id": story_id}, sort=[("version_number", -1)])
    if doc and str(doc.get("content") or "").strip():
        return doc
    return None


async def recover_eliminated_story(db: Database, story: dict,
                                   pass_score: float | None = None) -> dict:
    """单篇存量稿状态自愈（幂等、条件更新防并发）。

    eliminated/failed 且门禁全过→ready（留 elimination_recovery 痕，
    failed 注明原状态与错误）；ready 但 elimination 残留且门禁过→
    清 elimination。正文为空时从 short_story_versions 取正文复核，
    恢复时回填 content。不达标/数据不足原样返回（版本正文注入返回
    文档供诊断展示，不落库）。
    """
    if not story or story.get("status") not in (
            "eliminated", "failed", "ready"):
        return story
    if story.get("status") == "ready" and not story.get("elimination"):
        return story
    if pass_score is None:
        settings = await db.get_settings()
        pass_score = float(settings.get("short_story_pass_score",
                                        SHORT_STORY_PASS_SCORE))
    content = str(story.get("content") or "")
    version_doc = None
    if not content.strip():
        version_doc = await fetch_version_content(db, story)
        if version_doc:
            content = str(version_doc.get("content") or "")
    if story.get("status") == "ready":
        assessment = _gate_assessment(
            story, pass_score=float(pass_score),
            content=content or None, require_content=True)
        if not assessment["passed"]:
            return {**story, "content": content} if content else story
        metrics = {**assessment["base_metrics"],
                   "score": assessment["score"],
                   "submission_score": assessment["score"],
                   "review_total": assessment["review_total"],
                   "pass_score": float(pass_score),
                   "submission_line": float(pass_score),
                   "dimension_floor": KEY_DIMENSION_FLOOR,
                   "dimensions": assessment["dimensions"],
                   "elimination_reasons": [], "passed": True,
                   "passed_submission_line": True}
        risk_flags = [f for f in story.get("risk_flags") or []
                      if "未达标自动放行" not in str(f)
                      and "低于投稿线" not in str(f)
                      and not any(k in str(f)
                                  for k in _HARD_FLAG_KEYWORDS)]
        auto = story.get("auto_selected") \
            if isinstance(story.get("auto_selected"), dict) else None
        if auto is not None:
            auto = {**auto, "metrics": metrics, "risk_flags": risk_flags,
                    "continuity_major_count":
                        assessment["continuity_major_count"],
                    "critical_count": assessment["critical_count"]}
        updates: dict = {"elimination": None,
                         "submission_quality": metrics,
                         "auto_selected": auto, "risk_flags": risk_flags,
                         "error": None, "updated_at": now()}
        if content.strip() and not str(story.get("content") or "").strip():
            updates["content"] = content
            updates["actual_words"] = count_cjk_words(content)
        if not story.get("elimination_recovery"):
            updates["elimination_recovery"] = {
                "recovered_at": now(),
                "reason": "状态不一致自愈：已可投稿但淘汰记录残留，"
                          "门禁复核全过后清除",
                "previous_status": "ready", "previous_error": None,
                "previous_pass_score": assessment["old_pass_score"],
                "pass_score": float(pass_score),
                "score": assessment["score"],
                "review_total": assessment["review_total"],
                "version_number": story.get("current_version_number"),
                "previous_elimination": story.get("elimination"),
                "note": "已可投稿状态下淘汰记录残留，复核达标且无硬伤，"
                        "已清除淘汰记录"}
        query: dict = {"_id": story["_id"], "status": "ready"}
        if story.get("updated_at") is not None:
            query["updated_at"] = story["updated_at"]
        res = await db.col("short_stories").update_one(
            query, {"$set": updates})
        fresh = await db.col("short_stories").find_one(
            {"_id": story["_id"]})
        if res.matched_count:
            await db.log(
                "short_story",
                f"短故事《{story.get('title')}》已可投稿但淘汰记录残留，"
                "门禁复核全过已清除",
                project_id=story["_id"])
            return fresh or {**story, **updates}
        return fresh or story
    verdict = reevaluate_eliminated_story(
        story, pass_score=float(pass_score), content=content or None)
    if verdict is None:
        if content.strip() and not str(story.get("content") or "").strip():
            return {**story, "content": content}
        return story
    metrics, recovery = verdict["metrics"], verdict["recovery"]
    assessment = verdict["assessment"]
    auto = story.get("auto_selected") \
        if isinstance(story.get("auto_selected"), dict) else None
    if auto is not None:
        auto = {**auto, "metrics": metrics,
                "risk_flags": verdict["risk_flags"],
                "continuity_major_count":
                    assessment["continuity_major_count"],
                "critical_count": assessment["critical_count"]}
    recovered_story = {**story, "status": "ready",
                       "stage": "submission_package",
                       "content": verdict["content"],
                       "elimination": None,
                       "elimination_recovery": recovery,
                       "submission_quality": metrics,
                       "auto_selected": auto,
                       "risk_flags": verdict["risk_flags"]}
    updates = {
        "status": "ready", "stage": "submission_package",
        "content": verdict["content"],
        "elimination": None, "elimination_recovery": recovery,
        "submission_quality": metrics, "auto_selected": auto,
        "risk_flags": verdict["risk_flags"],
        "submission_package": build_submission_package(recovered_story, pass_score=float(pass_score)),
        "active_task_id": None, "ready_at": now(), "error": None,
        "progress": {"stage": "submission_package", "percent": 100,
                     "submission_score": metrics.get("submission_score")},
        "updated_at": now(),
    }
    if version_doc:
        updates["current_version_id"] = version_doc["_id"]
        if _num_or_none(version_doc.get("version_number")) is not None:
            updates["current_version_number"] = int(
                version_doc["version_number"])
    if not story.get("actual_words") or version_doc:
        updates["actual_words"] = count_cjk_words(verdict["content"])
    # 条件更新：仅当仍是读到的那版稿才恢复；并发下已被恢复/重新
    # 生成/改梗概回 draft 时 matched=0，不覆盖新状态
    query = {"_id": story["_id"], "status": story.get("status")}
    if story.get("updated_at") is not None:
        query["updated_at"] = story["updated_at"]
    res = await db.col("short_stories").update_one(query, {"$set": updates})
    fresh = await db.col("short_stories").find_one({"_id": story["_id"]})
    if res.matched_count:
        await db.log(
            "short_story",
            f"短故事《{story.get('title')}》状态自愈恢复可投稿："
            f"{recovery['note']}",
            project_id=story["_id"])
        return fresh or {**story, **updates}
    return fresh or story


def elimination_diagnosis(story: dict,
                          pass_score: float = SHORT_STORY_PASS_SCORE,
                          _assessment: dict | None = None) -> list[str]:
    """淘汰/失败原因诊断（纯函数）：达标但淘汰必须说清哪项硬伤。

    数据源并集同门禁评估；failed 首条写生成失败与 error，另列分数/
    硬伤阻断原因，与淘汰区分。eliminated/failed 时保证非空。
    """
    if not story or story.get("status") not in ("eliminated", "failed"):
        return []
    assessment = _assessment or _gate_assessment(
        story, pass_score=float(pass_score))
    reasons: list[str] = []
    if story.get("status") == "failed":
        error = str(story.get("error") or "").strip()
        reasons.append(f"生成失败：{error}" if error
                       else "生成失败（未记录具体错误）")
    for text in assessment["blocking_reasons"]:
        if text not in reasons:
            reasons.append(text)
    if assessment["passed"]:
        reasons.append(
            "分数达标且未见硬伤，淘汰状态残留，刷新后将自动复核恢复"
            if story.get("status") == "eliminated" else
            "分数达标且未见硬伤，失败状态残留，刷新后将自动复核恢复")
    if not reasons:
        reasons.append("未达投稿门禁（旧记录未保存具体原因），"
                       "请一键返工或重新生成")
    return reasons


async def recover_eliminated_stories(db: Database,
                                     pass_score: float | None = None) -> int:
    """启动扫描存量稿状态自愈：eliminated/failed 门禁全过恢复 ready，
    ready 淘汰记录残留清除。返回实际修复篇数，重复扫描幂等。"""
    if pass_score is None:
        settings = await db.get_settings()
        pass_score = float(settings.get("short_story_pass_score",
                                        SHORT_STORY_PASS_SCORE))
    recovered = 0
    query = {"$or": [{"status": {"$in": ["eliminated", "failed"]}},
                     {"status": "ready",
                      "elimination": {"$ne": None}}]}
    async for story in db.col("short_stories").find(query):
        out = await recover_eliminated_story(db, story,
                                             pass_score=pass_score)
        if out.get("status") == "ready" and (
                story.get("status") != "ready"
                or not out.get("elimination")):
            if story.get("status") != "ready" or story.get("elimination"):
                recovered += 1
    return recovered


# ==================== 一键返工（保留正文/大纲） ====================
_REWORK_SUGGESTIONS = {
    "投稿质量": "优先补开篇吸引力、冲突清晰度、反转合理性、结局情绪"
                "兑现并删重复注水，投稿质量分与严格审核总分均须达投稿线",
    "连续性": "逐条修复连续性矛盾（人物/时间/道具/因果），不得引入新矛盾",
    "合规": "删除或改写合规红线内容，复审合规须通过",
    "原创性": "改写重复/相似段落与情节表达，确保原创性复审通过",
    "开篇钩子": "开篇300字内抛出核心困境/冲突并带对白或疑问",
    "解锁点": "把最强解锁点提前到全文前30%以内并写进正文",
    "结尾反转": "结尾补反转/留白/回环，呼应开篇意象",
    "注水": "删填充套话与重复心理描写，用事件与对白推进",
    "字数档位": "调整篇幅落入目标档位，不靠注水凑字",
    "试读节点": "在前30%之后、结尾之前留出段落边界作试读节点",
}
_REASON_ISSUE_TYPES = {
    "critical_issue": "连续性", "continuity_major": "连续性",
    "compliance_redline": "合规", "originality_failed": "原创性",
    "hook_missing": "开篇钩子", "unlock_missing": "解锁点",
    "ending_missing": "结尾反转", "water_major": "注水",
    "tier_mismatch": "字数档位", "trial_node_invalid": "试读节点",
    "risk_flag_hard": "合规",
}


def build_rework_issues(story: dict,
                        pass_score: float = SHORT_STORY_PASS_SCORE,
                        content: str | None = None) -> list[dict]:
    """一键返工 pending_issues：淘汰原因转 issue + 最新审查 issues，
    去重；至少一条投稿质量 issue 含分数与阻断原因。"""
    assessment = _gate_assessment(story, pass_score=float(pass_score),
                                  content=content)
    score, review_total = assessment["score"], assessment["review_total"]
    blocking = [b for b in assessment["blocking_reasons"]]
    if not blocking:
        blocking = elimination_diagnosis(story, pass_score=pass_score)
    score_text = (
        f"投稿质量分 {score:g} / 严格审核总分 {review_total:g}"
        if score is not None and review_total is not None else
        "投稿质量分/严格审核总分未完整记录")
    issues: list[dict] = [{
        "type": "投稿质量", "category": "short_story", "severity": "major",
        "evidence_verified": True,
        "evidence": f"{score_text}，投稿线 {float(pass_score):g}；"
                    f"阻断原因：{'；'.join(blocking) if blocking else '状态残留'}",
        "location": "全篇",
        "suggestion": _REWORK_SUGGESTIONS["投稿质量"]}]
    seen = {("投稿质量", issues[0]["evidence"][:100])}

    def add(issue: dict):
        issue_type = str(issue.get("type") or "投稿质量")
        evidence = str(issue.get("evidence") or issue.get("label") or "")
        key = (issue_type, evidence[:100])
        if not evidence or key in seen:
            return
        seen.add(key)
        issues.append({
            "type": issue_type,
            "category": issue.get("category") or "short_story",
            "severity": issue.get("severity") or "major",
            "evidence_verified": issue.get("evidence_verified", True),
            "evidence": evidence,
            "location": issue.get("location") or "全篇",
            "suggestion": issue.get("suggestion")
            or _REWORK_SUGGESTIONS.get(issue_type, "按阻断原因逐项修复")})

    for item in assessment["normalized_reasons"]:
        if item["_category"] == "generic":
            continue
        issue_type = _REASON_ISSUE_TYPES.get(item["code"], "投稿质量")
        evidence = str(item.get("evidence") or "")
        if not evidence or re.fullmatch(r"[a-z_]+=[\d.]+", evidence):
            evidence = item.get("label") or evidence
        add({"type": issue_type, "severity": "major",
             "evidence": evidence,
             "suggestion": _REWORK_SUGGESTIONS.get(issue_type)})
    # 最新审查 issues（最后一轮记录，不限版本）
    reviews = [r for r in story.get("reviews") or []
               if isinstance(r, dict)]
    if reviews:
        entry = normalize_review_entry(reviews[-1])
        for issue in entry.get("issues") or []:
            if isinstance(issue, dict):
                add(issue)
    return issues


def build_rework_candidate(story: dict, pending_issues: list[dict],
                           pass_score: float = SHORT_STORY_PASS_SCORE,
                           content: str | None = None,
                           version_doc: dict | None = None) -> dict:
    """当前稿选优候选：返工后选优不丢失原稿（metrics/auto 计数齐全）。"""
    assessment = _gate_assessment(story, pass_score=float(pass_score),
                                  content=content)
    src = assessment["sources"]
    review = src["review"] or {}
    quality_leg = review.get("quality") \
        if isinstance(review.get("quality"), dict) else {}
    metrics = {**assessment["base_metrics"],
               "score": assessment["score"],
               "submission_score": assessment["score"],
               "review_total": assessment["review_total"],
               "pass_score": float(pass_score),
               "submission_line": float(pass_score),
               "dimension_floor": KEY_DIMENSION_FLOOR,
               "dimensions": assessment["dimensions"],
               "elimination_reasons": assessment["kept_reasons"],
               "passed": assessment["passed"],
               "passed_submission_line": assessment["passed"]}
    version_number = _num_or_none(
        (version_doc or {}).get("version_number")) \
        or _num_or_none(story.get("current_version_number")) or 1
    kept_codes = {r["code"] for r in assessment["kept_reasons"]}
    score = assessment["score"] or 0
    return {
        "version_number": int(version_number),
        "version_id": (version_doc or {}).get("_id")
        or story.get("current_version_id"),
        "title": story.get("title"),
        "total": assessment["review_total"],
        "scores": quality_leg.get("scores") or {},
        "critical_count": assessment["critical_count"],
        "continuity_major_count": assessment["continuity_major_count"],
        "quality_passed": bool(
            assessment["review_total"] is not None
            and assessment["review_total"] >= pass_score
            and not assessment["critical_count"]
            and not assessment["continuity_major_count"]),
        "originality_passed": "originality_failed" not in kept_codes,
        "compliance_passed": "compliance_redline" not in kept_codes
        and "risk_flag_hard" not in kept_codes,
        "submission_passed": assessment["passed"],
        "metrics": metrics,
        "selection_score": round(
            score - 5 * len(assessment["kept_reasons"]), 1),
        "issues": pending_issues,
        "originality_issues": [],
        "violations": [],
        "round": historical_max_round(story),
    }


def historical_max_round(story: dict) -> int:
    """历史最大审查轮次（reviews[].round）。"""
    rounds = [int(_num_or_none(r.get("round")) or 0)
              for r in story.get("reviews") or [] if isinstance(r, dict)]
    return max(rounds) if rounds else 0


# ==================== Agent 专用提示词（复用现有角色与模型任务类型） ====================
def _story_brief(story: dict) -> str:
    snap = story.get("topic_snapshot") or {}
    parts = [
        f"标题：{story.get('title') or '未定'}",
        f"题材：{story.get('genre') or '未分类'}",
        f"目标档位：{TIER_LABELS.get(story.get('target_tier'), '')}"
        f"（{TIER_RANGES.get(story.get('target_tier'), ('', ''))[0]}-"
        f"{TIER_RANGES.get(story.get('target_tier'), ('', ''))[1]}字），"
        f"目标字数：{story.get('target_words')}字",
        f"简介：{story.get('synopsis') or ''}",
        f"梗概：{story.get('premise') or ''}",
    ]
    if snap:
        parts.append("选题信息：" + safe_json_dumps(
            {k: snap.get(k) for k in ("core_conflict", "hook", "protagonist",
                                      "originality_notes", "target_audience")
             if snap.get(k)}, ensure_ascii=False)[:1200])
    if story.get("tags"):
        parts.append("标签：" + "、".join(story["tags"]))
    return "\n".join(parts)


async def outline_agent(db: Database, story: dict, task_id: str | None) -> dict:
    """剧情规划 Agent（plot_plan）出五段式大纲+简化设定卡+标题候选。"""
    proportions = genre_proportions(story.get("genre") or "")
    prop_text = "、".join(f"{n}{int(p * 100)}%"
                          for n, p in zip(SEGMENT_NAMES, proportions))
    system = (
        "【任务:short_story_outline】你是中文网络小说生产系统 Novel Factory 的"
        "剧情规划 Agent（兼总编口径），为番茄短故事设计五段式大纲与简化设定卡。"
        "所有内容必须原创，禁止照搬任何已有作品。只输出合法 JSON，不要围栏解释。\n"
        f"五段式固定为：{'/'.join(SEGMENT_NAMES)}；本题材比例参考 {prop_text}，"
        "前两段合计约30%，最强解锁点（身份/真相/能力/关系反转）必须落在前30%内。"
        "题材方向优先女性成长/年代言情/脑洞/玄幻仙侠/宫斗宅斗等，兼顾 IP 短剧/漫剧"
        "改编的场景感与对白密度。" + AVOID_RULES + "\n"
        "输出 JSON 结构：{\"title_candidates\":[str x5， 人设+冲突+悬念],"
        "\"synopsis\":str,\"setting_card\":{\"characters\":[{\"name\":str,"
        "\"role\":\"主角|配角|反派|其他\",\"identity\":str,\"personality\":str,"
        "\"motivation\":str}],\"world\":str,\"core_conflict\":str,"
        "\"ending_reversal\":str,\"theme\":str},"
        "\"outline\":[{\"name\":str,\"chapter_title\":str,"
        "\"target_words\":int,\"hook\":str,"
        "\"unlock_point\":str,\"reversal\":str,\"summary\":str} x5]}；"
        "chapter_title 是读者可见的章节标题（4-14字，有悬念感，"
        "禁止写钩子段/矛盾升级等内部结构词）")
    user = (_story_brief(story)
            + f"\n请按目标 {story.get('target_words')} 字设计五段式大纲，"
              "每段 target_words 之和约等于目标字数；困境钩子段写清开篇核心困境，"
              "矛盾升级段标注解锁点，秘密揭露/重大选择段写清秘密与选择，"
              "冲突爆发/核心反转段写清反转，情绪兑现/收束段写清情绪兑现与留白/回环。")
    res = await call_json(db, task_type="plot_plan", agent="plot_planner",
                          system=system, user=user,
                          project_id=story["_id"], task_id=task_id,
                          temperature=0.85, max_tokens=5000)
    parsed = res["parsed"] if isinstance(res["parsed"], dict) else {}
    if not (parsed.get("outline") or parsed.get("segments")):
        raise LLMJsonError("短故事大纲 Agent 未返回 outline")
    await log_agent_run(db, project_id=story["_id"], task_id=task_id,
                        agent="plot_planner", status="success",
                        input_summary=f"短故事《{story.get('title')}》五段式大纲",
                        output={"segments": len(parsed.get("outline") or [])},
                        llm=res, extra={"stage": "short_story_outline"})
    parsed["_model_attribution"] = attribution_from_result(
        res, agent="plot_planner", task_type="plot_plan",
        stage="short_story_outline")
    return parsed


async def _call_plain_segment(db: Database, *, marker: str, task_type: str,
                              system: str, user: str, story_id: str,
                              task_id: str | None, target_words: int,
                              temperature: float = 0.9,
                              segment_index: int | None = None) -> tuple[str, dict]:
    """分段纯文本调用（字数硬预算）：输出上限按段目标缩放，截断/不足才续写；
    超段硬上限（目标×1.15）先压缩重写该段一次，仍超则段落边界截断，
    绝不把超写段落原样拼进全篇。"""
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": user}]
    content, res = "", {}
    calls: list[dict] = []
    hard_max = segment_hard_max(target_words)
    # 输出上限随段目标缩放：1200字段不给8192 token 任其写到6000字
    seg_max_tokens = min(8192, max(1200, int(hard_max * 2.0)))
    for attempt in range(2):
        res = await call_llm(db, task_type=task_type, agent="writer",
                             messages=messages, project_id=story_id,
                             task_id=task_id, temperature=temperature,
                             max_tokens=seg_max_tokens)
        calls.append(res)
        try:
            _t, content = parse_plain_chapter(res["content"], "",
                                              allow_title=False)
        except ValueError:
            content = ""
        if content:
            break
        if attempt == 0:
            messages = messages + [{"role": "user", "content": (
                "上一次输出格式不对或为空。请只输出本段小说正文纯文本，"
                "不要标题、不要 JSON、不要围栏、不要解释。")}]
    if not content:
        raise LLMJsonError("模型未返回有效短故事段落正文")
    min_words = max(200, int(target_words * 0.75))
    continuations = 0
    while continuations < 3:
        words = count_cjk_words(content)
        truncated = res.get("finish_reason") == "length"
        if words >= hard_max:
            break  # 已达硬上限，不再续写
        if words >= min_words and not (truncated and words < target_words):
            break
        continuations += 1
        cont = [
            {"role": "system", "content": system},
            {"role": "user", "content": (
                "下面是本段已经写好的正文结尾部分，本段尚未写完"
                "（被截断或篇幅不足）。\n【已写正文结尾】\n"
                f"{content[-2500:]}\n请从断点处自然续写把本段写完整"
                f"（本段目标约 {target_words} 字），只输出续写正文纯文本，"
                "不要重复已写内容，不要标题，不要 JSON，不要解释。")},
        ]
        try:
            res = await call_llm(db, task_type=task_type, agent="writer",
                                 messages=cont, project_id=story_id,
                                 task_id=task_id, temperature=temperature,
                                 max_tokens=seg_max_tokens)
            calls.append(res)
            _t, more = parse_plain_chapter(res["content"], "",
                                           allow_title=False)
        except Exception:
            break
        more = _strip_overlap(content.rstrip(), more.strip())
        if not more:
            break
        content = content.rstrip() + "\n\n" + more
    if count_cjk_words(content) > hard_max:
        # 超段：只压缩重写该段（不整篇重写），失败/仍超则确定性截断
        seg_label = (f"第{segment_index + 1}段/共5段，"
                     if segment_index is not None else "")
        compress_user = (
            f"【本段】{seg_label}本段目标字数：{target_words}字，"
            f"硬上限{hard_max}字。当前段落{count_cjk_words(content)}字已超预算，"
            "请压缩重写本段：保留关键情节、冲突、反转与结尾衔接，"
            "删重复描写与注水，输出压缩后的本段完整正文纯文本，"
            f"严格控制在{target_words}字左右、不得超过{hard_max}字，"
            "不要标题、不要解释。\n【当前段落】\n" + content[:20000])
        try:
            res = await call_llm(
                db, task_type=task_type, agent="writer",
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": compress_user}],
                project_id=story_id, task_id=task_id,
                temperature=0.7, max_tokens=seg_max_tokens)
            calls.append(res)
            _t, compressed = parse_plain_chapter(res["content"], "",
                                                 allow_title=False)
            if compressed and count_cjk_words(compressed) < count_cjk_words(content):
                content = compressed
        except Exception:
            pass  # 压缩失败走确定性截断，不烧更多调用
    content, _truncated = truncate_to_word_budget(content, hard_max)
    attribution = merge_attributions(
        [attribution_from_result(c, agent="writer", task_type=task_type,
                                 stage=marker) for c in calls],
        agent="writer", task_type=task_type, stage=marker)
    return normalize_paragraphs(content), attribution


def _segment_system(marker: str, role: str) -> str:
    return (f"【任务:{marker}】你是中文网络小说生产系统 Novel Factory 的{role}，"
            "创作番茄短故事正文。所有内容必须原创，禁止照搬任何已有作品。"
            "只输出本段小说正文纯文本：不要标题、不要 JSON、不要围栏、不要解释。"
            "短句短段、每段1-3句通常不超过200字、对白独立成段、段间空行、"
            "中文全角标点、对白用中文引号“”。" + AVOID_RULES)


async def segment_agent(db: Database, story: dict, outline: list[dict],
                        setting_card: dict, index: int, prev_tail: str,
                        task_id: str | None,
                        target_override: int | None = None) -> tuple[str, dict]:
    seg = outline[index]
    seg_target = int(target_override or seg["target_words"])
    system = _segment_system("short_story_segment", "主笔 Agent")
    user = (
        _story_brief(story)
        + f"\n【设定卡】{safe_json_dumps(setting_card, ensure_ascii=False)[:1800]}"
        + f"\n【五段式大纲】{safe_json_dumps(outline, ensure_ascii=False)[:2500]}"
        + f"\n【本段】第{index + 1}段/共5段（{seg['name']}），"
          f"本段目标字数：{seg_target}字，硬上限{segment_hard_max(seg_target)}字"
          f"（超限将压缩/截断本段）。职责：{SEGMENT_GUIDES[index]}。"
          f"本段概要：{seg.get('summary') or ''}"
          + (f"；钩子：{seg['hook']}" if seg.get("hook") else "")
          + (f"；解锁点（必须写进本段并让处境实质变化）：{seg['unlock_point']}"
             if seg.get("unlock_point") else "")
          + (f"；反转：{seg['reversal']}" if seg.get("reversal") else "")
        + (f"\n【上一段结尾（自然衔接，不要重复）】\n{prev_tail[-800:]}"
           if prev_tail else "\n【开篇】第一段直接进入核心困境，不要背景铺陈。")
        + f"\n请写第{index + 1}段完整正文，约{seg_target}字，"
          f"不得超过{segment_hard_max(seg_target)}字。")
    content, attribution = await _call_plain_segment(
        db, marker="short_story_segment", task_type="chapter_draft",
        system=system, user=user, story_id=story["_id"], task_id=task_id,
        target_words=seg_target, segment_index=index)
    await log_agent_run(db, project_id=story["_id"], task_id=task_id,
                        agent="writer", status="success",
                        input_summary=f"短故事第{index + 1}段（{seg['name']}）正文",
                        output={"word_count": count_cjk_words(content)},
                        extra={"stage": "short_story_segment",
                               "segment_index": index,
                               "model_attribution": attribution})
    return content, attribution


async def revise_segment_agent(db: Database, story: dict, outline: list[dict],
                               setting_card: dict, index: int, segment_text: str,
                               issues: list[dict], round_no: int,
                               prev_tail: str, task_id: str | None,
                               whole_text: str = "") -> tuple[str, dict]:
    seg = outline[index] if index < len(outline) else {}
    # 返工目标以大纲段字数为准：超长稿先压缩回档位，绝不按当前字数保持篇幅
    target = max(300, int(seg.get("target_words") or 0)
                 or count_cjk_words(segment_text))
    compact = [{"no": i + 1, "type": it.get("type"),
                "category": it.get("category"), "severity": it.get("severity"),
                "evidence": it.get("evidence"), "location": it.get("location"),
                "suggestion": it.get("suggestion")}
               for i, it in enumerate(issues or []) if isinstance(it, dict)]
    system = _segment_system("short_story_revise", "主笔 Agent（返工阶段）")
    user = (
        _story_brief(story)
        + f"\n【设定卡】{safe_json_dumps(setting_card, ensure_ascii=False)[:1500]}"
        + f"\n【五段式大纲】{safe_json_dumps(outline, ensure_ascii=False)[:2000]}"
        + f"\n【本段】第{index + 1}段/共5段（{seg.get('name') or ''}），"
          f"本段目标字数：{target}字，硬上限{segment_hard_max(target)}字"
          f"（当前{count_cjk_words(segment_text)}字，超限必须压缩删注水）。"
        + (f"\n【上一段结尾（衔接参考）】\n{prev_tail[-600:]}" if prev_tail else "")
        + (f"\n【全篇原稿（连续性参考）】\n{whole_text[:24000]}"
           if whole_text else "")
        + "\n统一时间、地点、人物知情范围和证物去向。每个关键事件只发生一次，"
          "后续段落承接既有结果。补足人物决定的动机，开篇尽早呈现核心悬念。"
        + "\n【本段当前正文】\n"
        + (segment_text if len(segment_text) <= 9000
           else segment_text[:4000] + "\n……（中段省略，压缩时保留关键情节）……\n"
           + segment_text[-4000:])
        + f"\n【审稿意见（第{round_no}轮返工，共{len(compact)}条，"
          "与本段相关者须逐条关闭；开篇钩子/前30%解锁/结尾反转/注水问题优先）】\n"
        + safe_json_dumps(compact, ensure_ascii=False)[:6000]
        + f"\n请输出修订后的第{index + 1}段完整正文（不要只给片段），"
          f"严格控制在{target}字左右、不得超过{segment_hard_max(target)}字，"
          "从第一句完整写起，不得从残句开始。")
    content, attribution = await _call_plain_segment(
        db, marker="short_story_revise", task_type="chapter_revise",
        system=system, user=user, story_id=story["_id"], task_id=task_id,
        target_words=target, temperature=0.85, segment_index=index)
    await log_agent_run(db, project_id=story["_id"], task_id=task_id,
                        agent="writer", status="success",
                        input_summary=f"短故事第{round_no}轮返工第{index + 1}段",
                        output={"word_count": count_cjk_words(content)},
                        extra={"stage": "short_story_revise",
                               "segment_index": index, "round": round_no,
                               "model_attribution": attribution})
    return content, attribution


# ---- 三路审查专用函数（角色/模型任务类型沿用现有，提示词加短故事标准） ----
def _review_context(story: dict, outline: list[dict],
                    setting_card: dict) -> str:
    return (_story_brief(story)
            + f"\n【设定卡】{safe_json_dumps(setting_card, ensure_ascii=False)[:1500]}"
            + f"\n【五段式大纲】{safe_json_dumps(outline, ensure_ascii=False)[:2000]}")


def _chunks(text: str, size: int | None = None) -> list[str]:
    from .agents import _text_chunks
    if size is None:
        # 分片数随字数控制（每路最多3片）：超长稿先压缩拦截，
        # 审查不再按16000字一片无限分片烧调用预算
        size = max(16000, -(-len(text or "") // 3))
    return _text_chunks(text, size)


async def quality_review_short(db: Database, story: dict, outline: list[dict],
                               setting_card: dict, text: str, *,
                               task_id: str | None, round_no: int,
                               version_number: int) -> dict:
    system = (
        "【任务:short_story_quality_review】你是 Novel Factory 的质量审查 Agent，"
        "独立审稿番茄短故事，六维度评分并给出原文证据。只输出合法 JSON。\n"
        "短故事标准：开篇300-500字核心困境/反转钩子（创作经验）、前30%最强解锁点、"
        "五段式推进（困境钩子/矛盾升级/秘密揭露·重大选择/冲突爆发·核心反转/"
        "情绪兑现·收束）、结尾反转/留白/回环、短句短段对白独立、无注水重复；"
        "连续性硬伤（时间线/人物状态/与大纲设定矛盾）标 category=continuity、"
        "severity 至少 major；逐字校对错别字标 category=typo 并给 original/"
        "replacement；只有致命硬伤标 critical，普通 major/minor 不阻断达标稿。\n"
        "输出 JSON：{\"scores\":{\"plot_advance\":0-100,\"character\":0-100,"
        "\"language\":0-100,\"scene_detail\":0-100,\"readability\":0-100,"
        "\"coherence\":0-100},\"issues\":[{\"type\":str,"
        "\"category\":\"typo|continuity|other\","
        "\"severity\":\"critical|major|minor\",\"evidence\":\"逐字引用原文\","
        "\"location\":str,\"original\":str,\"replacement\":str,"
        "\"suggestion\":str}],\"summary\":str}")
    chunks = _chunks(text)
    weighted = {k: 0.0 for k, _ in QUALITY_DIMS}
    total_weight, all_issues, summaries, last_res = 0, [], [], {}
    ok_calls: list[dict] = []
    for idx, chunk in enumerate(chunks):
        user = (_review_context(story, outline, setting_card)
                + (f"\n【分片审查】全文分{len(chunks)}片，本片第{idx + 1}片，"
                   "只审本片，不要因看不到其他片报缺失。" if len(chunks) > 1 else "")
                + f"\n【待审短故事 v{version_number} 第{round_no}轮】"
                  f"《{story.get('title')}》\n{chunk}\n请审查并严格输出 JSON。")
        parsed = None
        for _attempt in range(2):
            res = await call_json(db, task_type="quality_review",
                                  agent="quality_reviewer", system=system,
                                  user=user, project_id=story["_id"],
                                  task_id=task_id, temperature=0.2,
                                  max_tokens=6000)
            last_res = res
            cand = res["parsed"] if isinstance(res["parsed"], dict) else {}
            raw_scores = cand.get("scores")
            valid = isinstance(raw_scores, dict) and all(
                k in raw_scores and not isinstance(raw_scores[k], bool)
                and isinstance(raw_scores[k], (int, float))
                and 0 <= float(raw_scores[k]) <= 100
                for k, _ in QUALITY_DIMS)
            chunk_issues = None
            if valid:
                try:
                    chunk_issues = checks.validate_review_issues(
                        cand.get("issues"), field="issues")
                except checks.ReviewValidationError:
                    valid = False
            if valid:
                parsed = cand
                ok_calls.append(res)
                parsed["_issues"] = checks.verify_evidence(chunk_issues, chunk)
                break
            user += ("\n上一次输出无效（scores/issues 畸形）。请重新输出完整 JSON："
                     "scores 六维度0-100，severity 只能 critical/major/minor，"
                     "evidence 逐字引用原文。")
        if parsed is None:
            raise LLMJsonError("短故事质量审查输出无效，拒绝猜测判定")
        weight = max(1, len(chunk))
        total_weight += weight
        for k, _ in QUALITY_DIMS:
            weighted[k] += float(parsed["scores"][k]) * weight
        all_issues.extend(parsed.get("_issues") or [])
        if parsed.get("summary"):
            summaries.append(str(parsed["summary"]))
    scores = {k: round(weighted[k] / total_weight, 1) for k, _ in QUALITY_DIMS}
    total = round(sum(scores.values()) / len(QUALITY_DIMS), 1)
    issues = checks.merge_issues(all_issues)
    await log_agent_run(db, project_id=story["_id"], task_id=task_id,
                        agent="quality_reviewer", status="success",
                        input_summary=f"短故事 v{version_number} 第{round_no}轮质量审查",
                        output={"scores": scores, "total": total,
                                "issues": issues}, llm=last_res)
    return {"scores": scores, "llm_total": total, "issues": issues,
            "summary": "；".join(summaries), "llm": last_res,
            "model_attribution": merge_attributions(
                [attribution_from_result(c, agent="quality_reviewer",
                                         task_type="quality_review")
                 for c in ok_calls],
                agent="quality_reviewer", task_type="quality_review")}


async def originality_review_short(db: Database, story: dict,
                                   outline: list[dict], setting_card: dict,
                                   text: str, *, task_id: str | None,
                                   round_no: int, version_number: int,
                                   compare_docs: list[dict]) -> dict:
    system = (
        "【任务:short_story_originality_review】你是 Novel Factory 的原创性审查 "
        "Agent，检查短故事与短故事库/长篇章节的重复、相似与过度借鉴。"
        "只输出合法 JSON。检测不是绝对原创证明，不得声称绝对原创；"
        "水字、抄袭、重复可能取消活动激励，须严格指出。\n"
        "输出 JSON：{\"risk_level\":\"低|中|高\","
        "\"similarities\":[{\"source\":str,\"evidence\":str,\"similarity\":str}],"
        "\"issues\":[{\"type\":str,\"severity\":\"critical|major|minor\","
        "\"evidence\":\"逐字引用原文\",\"suggestion\":str}],\"summary\":str}")
    chunks = _chunks(text)
    risks, similarities, all_issues, summaries, last_res = [], [], [], [], {}
    ok_calls: list[dict] = []
    for idx, chunk in enumerate(chunks):
        user = (_review_context(story, outline, setting_card)
                + (f"\n【分片审查】全文分{len(chunks)}片，本片第{idx + 1}片。"
                   if len(chunks) > 1 else "")
                + f"\n【待检短故事 v{version_number} 第{round_no}轮】\n{chunk}\n"
                + "【系统相似度初筛（8-gram重合，含短故事库与长篇章节）】"
                + safe_json_dumps(compare_docs[:6], ensure_ascii=False)[:1500]
                + "\n请输出原创性审查 JSON。")
        parsed = None
        for _attempt in range(2):
            res = await call_json(db, task_type="originality_review",
                                  agent="originality_reviewer", system=system,
                                  user=user, project_id=story["_id"],
                                  task_id=task_id, temperature=0.2,
                                  max_tokens=5000)
            last_res = res
            cand = res["parsed"] if isinstance(res["parsed"], dict) else {}
            try:
                if checks.strict_risk(cand.get("risk_level")) is None:
                    raise checks.ReviewValidationError("risk_level 未知")
                chunk_issues = checks.validate_review_issues(
                    cand.get("issues"), field="issues")
                if not isinstance(cand.get("similarities"), list) or \
                        any(not isinstance(x, dict)
                            for x in cand["similarities"]):
                    raise checks.ReviewValidationError("similarities 畸形")
            except checks.ReviewValidationError:
                user += ("\n上一次输出结构无效。请重新输出：risk_level 只能低/中/高，"
                         "issues/similarities 为数组，evidence 逐字引用原文。")
                continue
            parsed = cand
            ok_calls.append(res)
            parsed["_issues"] = checks.verify_evidence(chunk_issues, chunk)
            break
        if parsed is None:
            raise LLMJsonError("短故事原创性审查输出无效，拒绝猜测判定")
        risks.append(checks.strict_risk(parsed.get("risk_level")))
        similarities.extend(parsed["similarities"])
        all_issues.extend(parsed.get("_issues") or [])
        if parsed.get("summary"):
            summaries.append(str(parsed["summary"]))
    risk = max(risks, key=lambda r: {"无": 0, "低": 1, "未知": 2, "中": 3,
                                     "高": 4}.get(r, 2)) if risks else "未知"
    issues = checks.merge_issues(all_issues)
    await log_agent_run(db, project_id=story["_id"], task_id=task_id,
                        agent="originality_reviewer", status="success",
                        input_summary=f"短故事 v{version_number} 原创性审查",
                        output={"risk_level": risk, "issues": issues},
                        llm=last_res)
    return {"risk_level": risk, "similarities": similarities,
            "issues": issues, "summary": "；".join(summaries), "llm": last_res,
            "model_attribution": merge_attributions(
                [attribution_from_result(c, agent="originality_reviewer",
                                         task_type="originality_review")
                 for c in ok_calls],
                agent="originality_reviewer", task_type="originality_review")}


async def compliance_review_short(db: Database, story: dict,
                                  outline: list[dict], setting_card: dict,
                                  text: str, *, task_id: str | None,
                                  round_no: int, version_number: int,
                                  prefilter_hits: list[dict]) -> dict:
    system = (
        "【任务:short_story_compliance_review】你是 Novel Factory 的合规审查 "
        "Agent，独立执行且一票否决：法律法规、平台内容要求、未成年人保护、"
        "版权与人物侵权。只输出合法 JSON。短故事特别避开校园暴力、过度灵异"
        "恐怖、犯罪细节描写；存在 critical/major 违规必须 passed=false。\n"
        "输出 JSON：{\"passed\":bool,\"risk_level\":\"无|低|中|高\","
        "\"violations\":[{\"category\":str,"
        "\"severity\":\"critical|major|minor\",\"evidence\":\"引用原文\","
        "\"reason\":str,\"suggestion\":str}],\"summary\":str}")
    chunks = _chunks(text)
    risks, all_violations, summaries, last_res = [], [], [], {}
    ok_calls: list[dict] = []
    all_passed = True
    for idx, chunk in enumerate(chunks):
        user = (_review_context(story, outline, setting_card)
                + (f"\n【分片审查】全文分{len(chunks)}片，本片第{idx + 1}片。"
                   if len(chunks) > 1 else "")
                + f"\n【待审短故事 v{version_number} 第{round_no}轮】\n{chunk}\n"
                + (f"【系统初筛命中（须逐条核实，命中不等于违规）】"
                   f"{safe_json_dumps(prefilter_hits, ensure_ascii=False)[:1500]}\n"
                   if prefilter_hits else "")
                + "请输出合规审查 JSON。")
        parsed, passed = None, None
        for _attempt in range(2):
            res = await call_json(db, task_type="compliance_review",
                                  agent="compliance_reviewer", system=system,
                                  user=user, project_id=story["_id"],
                                  task_id=task_id, temperature=0.1,
                                  max_tokens=5000)
            last_res = res
            cand = res["parsed"] if isinstance(res["parsed"], dict) else {}
            passed = checks.normalize_bool(cand.get("passed"))
            try:
                if checks.strict_risk(cand.get("risk_level")) is None:
                    raise checks.ReviewValidationError("risk_level 未知")
                chunk_v = checks.validate_review_issues(
                    cand.get("violations"), field="violations")
            except checks.ReviewValidationError:
                passed, chunk_v = None, []
            if passed is not None:
                parsed = cand
                ok_calls.append(res)
                parsed["_violations"] = checks.verify_evidence(chunk_v, chunk)
                break
            user += ("\n上一次输出无效。请重新输出：passed 必须是 true/false，"
                     "risk_level 只能无/低/中/高，evidence 逐字引用原文。")
        if parsed is None:
            raise LLMJsonError("短故事合规审查输出无效，拒绝猜测通过与否")
        risk = checks.strict_risk(parsed.get("risk_level"))
        risks.append(risk)
        violations = parsed.get("_violations") or []
        all_violations.extend(violations)
        if risk == "高" or any(v.get("severity") in ("critical", "major")
                               for v in violations):
            passed = False
        all_passed = all_passed and bool(passed)
        if parsed.get("summary"):
            summaries.append(str(parsed["summary"]))
    risk = max(risks, key=lambda r: {"无": 0, "低": 1, "未知": 2, "中": 3,
                                     "高": 4}.get(r, 2)) if risks else "未知"
    violations = checks.merge_issues(all_violations)
    await log_agent_run(db, project_id=story["_id"], task_id=task_id,
                        agent="compliance_reviewer", status="success",
                        input_summary=f"短故事 v{version_number} 合规审查",
                        output={"passed": all_passed, "risk_level": risk,
                                "violations": violations}, llm=last_res)
    return {"passed": all_passed, "risk_level": risk,
            "violations": violations, "summary": "；".join(summaries),
            "llm": last_res,
            "model_attribution": merge_attributions(
                [attribution_from_result(c, agent="compliance_reviewer",
                                         task_type="compliance_review")
                 for c in ok_calls],
                agent="compliance_reviewer", task_type="compliance_review")}


# ==================== 生产管线 ====================
async def mark_story_failed(db: Database, task: dict, reason: str) -> None:
    """任务失败/取消/超时副作用：短故事置 failed（不触碰长篇章节）。
    已 ready/eliminated 的故事不降级；active_task_id 不匹配时不覆盖。"""
    story_id = (task.get("payload") or {}).get("story_id") or task.get("project_id")
    if not story_id:
        return
    # 原子条件写回：状态/active_task_id 在同一 update 里校验，
    # 防读后并发下新任务已认领/已 ready 时旧任务失败副作用覆盖
    await db.col("short_stories").update_one(
        {"_id": story_id,
         "status": {"$nin": ["ready", "eliminated", "archived"]},
         "$or": [{"active_task_id": task.get("_id")},
                 {"active_task_id": None},
                 {"active_task_id": {"$exists": False}}]},
        {"$set": {"status": "failed", "error": str(reason)[:500],
                  "active_task_id": None,
                  "progress": {"stage": "failed", "percent": 100,
                               "error": str(reason)[:200]},
                  "updated_at": now()}})


def _generation_key(story: dict, outline: list[dict]) -> str:
    raw = safe_json_dumps({"outline": outline,
                           "target_words": story.get("target_words"),
                           "premise": story.get("premise") or ""})
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


async def _add_short_version(db: Database, story_id: str, version_number: int,
                             title: str, content: str, source: str,
                             task_id: str | None,
                             extra: dict | None = None) -> dict:
    """落短故事版本（幂等）：同 story+version 已存在则复用已落版本。

    fencing：故事已被删除/归档或 active_task_id 已被其他任务认领时
    拒绝落版本（防删除竞态产生孤儿版本）；插入后复检，竞态下自删。
    """
    async def _fenced() -> bool:
        if not task_id:
            return True
        story = await db.col("short_stories").find_one(
            {"_id": story_id}, {"active_task_id": 1, "status": 1})
        return bool(story) and story.get("status") != "archived" \
            and story.get("active_task_id") in (None, task_id)
    if not await _fenced():
        raise LeaseLost("短故事已被删除/归档或被其他任务认领，版本未落库")
    existing = await db.col("short_story_versions").find_one(
        {"story_id": story_id, "version_number": version_number})
    if existing:
        return existing
    doc = {"_id": _det_id("sver_", story_id, version_number),
           "story_id": story_id, "version_number": version_number,
           "title": title, "content": content,
           "word_count": count_cjk_words(content), "source": source,
           "task_id": task_id, "created_at": now(),
           "shingle_hashes": shingle_hashes(content)}
    if extra:
        doc.update(extra)
    try:
        await db.col("short_story_versions").insert_one(doc)
    except DuplicateKeyError:
        existing = await db.col("short_story_versions").find_one(
            {"story_id": story_id, "version_number": version_number})
        if existing:
            return existing
        raise
    if not await _fenced():
        # 插入与删除竞态：自删刚落版本，不留孤儿
        await db.col("short_story_versions").delete_one({"_id": doc["_id"]})
        raise LeaseLost("短故事已被删除/归档或被其他任务认领，版本已回滚")
    return doc


async def _next_version_number(db: Database, story_id: str) -> int:
    latest = await db.col("short_story_versions").find_one(
        {"story_id": story_id}, sort=[("version_number", -1)])
    return int((latest or {}).get("version_number") or 0) + 1


async def _originality_for_short(db: Database, story: dict, text: str,
                                 settings: dict) -> dict:
    """原创性候选：短故事库内其他篇（shingle 索引）+ 长篇已归档章节。"""
    current_hashes = shingle_hashes(text)
    story_docs: list[dict] = []
    if current_hashes:
        pipeline = [
            {"$match": {"_id": {"$ne": story["_id"]},
                        "shingle_hashes": {"$in": current_hashes}}},
            {"$project": {"title": 1,
                          "overlap_count": {"$size": {"$setIntersection":
                                                      ["$shingle_hashes",
                                                       current_hashes]}},
                          "hash_count": {"$size": {"$ifNull":
                                                   ["$shingle_hashes", []]}}}}]
        async for d in db.col("short_stories").aggregate(pipeline):
            story_docs.append({
                "chapter_id": d["_id"], "story_id": d["_id"],
                "source_type": "short_story", "source_id": d["_id"],
                "project_id": d["_id"], "chapter_number": None,
                "title": d.get("title") or "",
                "overlap_count": d.get("overlap_count", 0),
                "hash_count": d.get("hash_count", 0)})
        # 存量短故事无哈希时有限回退现算（不全量拉正文）
        async for d in db.col("short_stories").find(
                {"_id": {"$ne": story["_id"]}, "content": {"$ne": ""},
                 "$or": [{"shingle_hashes": {"$exists": False}},
                         {"shingle_hashes": []}, {"shingle_hashes": None}]},
                {"title": 1, "content": 1}).limit(20):
            story_docs.append({
                "chapter_id": d["_id"], "story_id": d["_id"],
                "source_type": "short_story", "source_id": d["_id"],
                "project_id": d["_id"], "chapter_number": None,
                "title": d.get("title") or "",
                "shingle_hashes": shingle_hashes(d.get("content") or "")})
    _own, chapter_docs = await _originality_candidates(
        db, story["_id"], 0, current_hashes)
    for d in chapter_docs:
        d["source_type"] = "chapter"
        d["source_id"] = d.get("chapter_id")
    story_sim = checks.originality_similarity(text, story_docs, current_hashes)
    chapter_sim = checks.originality_similarity(text, chapter_docs,
                                                current_hashes)
    issues: list[dict] = []
    internal_thr = float(settings.get("originality_internal_threshold", 0.55))
    cross_thr = float(settings.get("originality_cross_threshold", 0.55))
    for s_ in story_sim["top"][:2]:
        if s_["score"] >= internal_thr:
            issues.append({"type": "短故事相似", "severity": "major",
                           "evidence": f"与短故事《{s_['title']}》8-gram重合度 {s_['score']}",
                           "evidence_verified": True, "source": "deterministic",
                           "suggestion": "改写高度相似片段，避免重复/抄袭取消激励"})
    for s_ in chapter_sim["top"][:2]:
        if s_["score"] >= cross_thr:
            issues.append({"type": "与长篇章节相似", "severity": "major",
                           "evidence": f"与长篇第{s_['chapter_number']}章《{s_['title']}》8-gram重合度 {s_['score']}",
                           "evidence_verified": True, "source": "deterministic",
                           "suggestion": "核实是否为过度借鉴并改写"})
    # 局部相似：对重合最高的候选取正文算滑窗峰值/最长重合
    for docs, kind, col in ((story_docs, "短故事局部相似", "short_stories"),
                            (chapter_docs, "与长篇章节局部相似", "chapters")):
        for cand in sorted(docs, key=lambda d: -(d.get("overlap_count") or 0))[:3]:
            if not cand.get("overlap_count"):
                continue
            other = await db.col(col).find_one(
                {"_id": cand.get("source_id")}, {"content": 1, "title": 1})
            if not other or not other.get("content"):
                continue
            loc = checks.local_similarity(text, other["content"])
            if loc["longest_run"] >= 120 or loc["window_peak"] >= 0.8:
                issues.append({
                    "type": kind, "severity": "major",
                    "evidence": (f"与《{other.get('title') or ''}》局部高度相似："
                                 f"最长连续重合 {loc['longest_run']} 字，"
                                 f"滑窗峰值 {loc['window_peak']}"),
                    "location": "局部段落", "evidence_verified": True,
                    "source": "deterministic",
                    "suggestion": "改写局部照抄/高度相似段落"})
    return {"story_similarity": story_sim, "chapter_similarity": chapter_sim,
            "compare_docs": story_sim["top"] + chapter_sim["top"],
            "issues": issues,
            "max_score": max(story_sim["max_score"], chapter_sim["max_score"])}


def _dedupe_det(issues: list[dict]) -> list[dict]:
    out, seen = [], set()
    for i in issues:
        key = (i.get("type"), i.get("severity"),
               str(i.get("evidence") or "")[:60])
        if key in seen:
            continue
        seen.add(key)
        out.append(i)
    return out


async def produce_short_story(db: Database, task: dict) -> dict:
    """短故事生产主流程：档位决策校验→大纲→分段生成→三路审查↔返工→
    校对→ready+投稿包；投稿质量分低于投稿线且返工耗尽→eliminated。
    每阶段持久化 checkpoint + story.progress，断点重入不重复生成
    已完成段/版本。"""
    settings = await db.get_settings()
    task_id = task["_id"]
    story_id = (task.get("payload") or {}).get("story_id") or task.get("project_id")
    checkpoint: dict = dict(task.get("checkpoint") or {})
    owner, token = task.get("locked_by"), task.get("execution_token")

    def _expect() -> dict | None:
        expect = {}
        if owner:
            expect["locked_by"] = owner
        if token:
            expect["execution_token"] = token
        return expect or None

    async def save(**fields):
        await _save_checkpoint(db, task_id, checkpoint, locked_by=owner,
                               execution_token=token, **fields)

    async def check_point():
        await _pause_if_requested(db, task_id, locked_by=owner,
                                  execution_token=token)

    async def set_story(**fields):
        # fencing 写回：只有仍认领本任务（active_task_id=task_id）且
        # 未归档才写；被删除/归档/新任务接管时旧执行体立即中止，
        # 不覆盖新状态、不复活已删故事
        fields["updated_at"] = now()
        res = await db.col("short_stories").update_one(
            {"_id": story_id, "active_task_id": task_id,
             "status": {"$ne": "archived"}}, {"$set": fields})
        if not res.matched_count:
            raise LeaseLost(
                "短故事已被删除/归档或被其他任务认领，旧执行体中止写入")

    async def transition(to_status: str, reason: str, **extra):
        fresh = await _refresh_task(db, task_id)
        ok = await db.transition_task(fresh, to_status, reason,
                                      extra_set=extra or None,
                                      expect=_expect())
        if (owner or token) and not ok:
            raise LeaseLost("任务租约已转移，旧执行体中止")
        if to_status in ("APPROVED", "FAILED"):
            await db.col("agent_tasks").update_one(
                {"_id": task_id, "status": to_status},
                {"$set": {"finished_at": now()}})

    story = await db.col("short_stories").find_one({"_id": story_id})
    if not story:
        raise ValueError("短故事不存在")
    # 档位决策校验（先定档再策划）：目标档位/字数不一致直接失败留痕，
    # 不带着错档位生成。默认档位在创建时已定为超短优先。
    validate_target(story.get("target_tier") or "ultra_short",
                    int(story.get("target_words") or 0))
    # 陈旧重复任务守卫：故事已 ready 且完成时间不早于本任务创建，
    # 说明本任务是重复入队，幂等跳过不重复生成版本。
    if story.get("status") in ("ready", "eliminated") \
            and not checkpoint.get("stage") \
            and story.get("ready_at") and task.get("created_at") \
            and story["ready_at"] >= task["created_at"]:
        checkpoint["stage"] = "done"
        await save(result={"story_id": story_id, "skipped": True,
                           "status": story["status"]})
        await transition("APPROVED", "短故事已完成，重复任务幂等跳过")
        return {"skipped": True, "story_id": story_id,
                "status": story["status"]}
    if checkpoint.get("stage") == "done":
        await transition("APPROVED", "检查点已完成，补齐任务终态")
        return checkpoint.get("result") or {"done": True, "story_id": story_id}
    if checkpoint.get("stage") in ("failed", "eliminated"):
        # 人工重试：保留大纲/段落/最新稿，从审查或生成继续
        checkpoint["stage"] = "review" if checkpoint.get("current_content") \
            else "generating"
        checkpoint["rework_count"] = 0
        checkpoint["round"] = int(checkpoint.get("round") or 0)
        await save()

    max_rework = int(task.get("max_rework")
                     or settings.get("max_rework_rounds", 3))
    pass_score = float(settings.get("short_story_pass_score",
                                    SHORT_STORY_PASS_SCORE))
    target_words = int(story["target_words"])
    # 调用预算预估（生成前校验）：预计超单任务调用上限先调低返工轮次，
    # 调到0轮仍超则明确提示调高上限，不烧到上限才失败。
    call_budget = estimate_call_budget(
        target_words, story.get("target_tier"), max_rework,
        int(settings.get("max_llm_calls_per_task") or 0))
    checkpoint["call_budget"] = call_budget
    if not call_budget["feasible"]:
        raise LLMError(
            f"预计本篇至少需要 {call_budget['estimated_calls']} 次模型调用，"
            f"超过单任务模型调用上限 {call_budget['call_limit']} 次；"
            "请在系统配置调高「单任务模型调用上限」后重新生成"
            "（已生成进度保留，不会从头重烧）")
    if call_budget["adjusted"]:
        max_rework = call_budget["effective_rework_rounds"]
        checkpoint["max_rework_adjusted"] = max_rework
        await db.log("short_story",
                     f"短故事调用预算预估 {call_budget['estimated_calls']} 次"
                     f"（上限 {call_budget['call_limit']} 次），返工轮次自动调为 "
                     f"{max_rework} 轮，避免烧到调用上限才失败",
                     level="WARNING", project_id=story_id, task_id=task_id)
    # 原子认领：active_task_id 为空/本任务才认领；已被其他活跃任务
    # 认领或已归档/删除时旧执行体中止（防双任务并发写同一故事）
    claim = await db.col("short_stories").update_one(
        {"_id": story_id, "status": {"$ne": "archived"},
         "$or": [{"active_task_id": task_id},
                 {"active_task_id": None},
                 {"active_task_id": {"$exists": False}}]},
        {"$set": {"active_task_id": task_id, "error": None,
                  "call_budget": call_budget, "updated_at": now()}})
    if not claim.matched_count:
        raise LeaseLost("短故事已被其他任务认领或已归档/删除，旧执行体中止")

    # ---------- 1. 五段式大纲 + 设定卡 ----------
    outline = checkpoint.get("outline") or story.get("outline")
    setting_card = checkpoint.get("setting_card") or story.get("setting_card")
    if not outline:
        await set_story(status="generating", stage="outline",
                        progress={"stage": "outline", "percent": 10,
                                  "segments_done": 0, "segments_total": 5})
        checkpoint["stage"] = "outline"
        await save()
        await check_point()
        raw = await outline_agent(db, story, task_id)
        outline_attribution = raw.pop("_model_attribution", None)
        snap = story.get("topic_snapshot") or {}
        outline, corrections = normalize_outline(
            raw.get("outline") or raw.get("segments"), target_words,
            premise=story.get("premise") or story.get("synopsis") or "",
            core_conflict=(raw.get("setting_card") or {}).get("core_conflict")
                          or snap.get("core_conflict") or "",
            genre=story.get("genre") or "")
        setting_card = normalize_setting_card(raw.get("setting_card"), story)
        titles = []
        for t in raw.get("title_candidates") or []:
            t = str(t or "").strip()[:60]
            if t and t not in titles:
                titles.append(t)
        checkpoint.update({"outline": outline, "setting_card": setting_card,
                           "title_candidates": titles,
                           "outline_attribution": outline_attribution,
                           "outline_corrections": corrections,
                           "stage": "generating"})
        story_updates = {"outline": outline, "setting_card": setting_card,
                         "title_candidates": titles,
                         "outline_attribution": outline_attribution,
                         "outline_corrections": corrections}
        if raw.get("synopsis") and not story.get("synopsis"):
            story_updates["synopsis"] = str(raw["synopsis"])[:500]
        await set_story(**story_updates)
        story = await db.col("short_stories").find_one({"_id": story_id})
        await save()
    else:
        # 已归一化大纲直接复用（重复归一化会漂移段字数、使分段断点失效）；
        # 仅当结构校验不合格时才重新归一化修正。
        corrections = []
        if validate_outline(outline, target_words):
            outline, corrections = normalize_outline(
                outline, target_words,
                premise=story.get("premise") or "",
                core_conflict=(setting_card or {}).get("core_conflict") or "",
                genre=story.get("genre") or "")
        setting_card = normalize_setting_card(setting_card, story)
        checkpoint.update({"outline": outline, "setting_card": setting_card})
        if story.get("outline") != outline:
            await set_story(outline=outline, setting_card=setting_card,
                            outline_corrections=corrections)
    problems = validate_outline(outline, target_words)
    if problems:
        raise LLMError("五段式大纲校验未通过：" + "；".join(problems))

    # ---------- 2. 分段生成正文 ----------
    gen_key = _generation_key(story, outline)
    segments: dict = {}
    if checkpoint.get("generation_key") == gen_key:
        segments = dict(checkpoint.get("segments") or {})
    elif story.get("generation_key") == gen_key:
        segments = dict(story.get("generation_segments") or {})
    checkpoint["generation_key"] = gen_key
    checkpoint["segments"] = segments
    segment_attributions = dict(checkpoint.get("segment_attributions") or {})
    if not checkpoint.get("current_content") and not checkpoint.get("round") \
            and not checkpoint.get("rounds_restored"):
        # 新任务断点续跑：沿用故事历史审查轮次/返工计数，避免轮次归零重复
        hist = [int(r.get("round") or 0)
                for r in (story.get("reviews") or [])]
        if hist:
            checkpoint["round"] = max(hist)
            checkpoint["rework_count"] = max(0, max(hist) - 1)
        checkpoint["rounds_restored"] = True
    if checkpoint.get("stage") in (None, "outline", "generating") \
            and not checkpoint.get("current_content"):
        await set_story(status="generating", stage="generating")
        hard_cap = hard_word_cap(target_words, story.get("target_tier"))
        # 存量/断点段落先按段硬预算截断，超长段不原样拼进全篇
        for _k in list(segments):
            _idx = int(_k) if str(_k).isdigit() else 0
            if 0 <= _idx < 5 and segments.get(_k):
                segments[_k], _ = truncate_to_word_budget(
                    segments[_k],
                    segment_hard_max(int(outline[_idx]["target_words"])))
        prev_tail = ""
        for i in range(5):
            key = str(i)
            if segments.get(key):
                prev_tail = segments[key]
                continue
            if checkpoint.get("budget_early_ending") and i < 4:
                continue  # 已决定停中间段收束，不回头生成
            await check_point()
            cumulative = sum(count_cjk_words(v) for v in segments.values() if v)
            remaining = hard_cap - cumulative
            if i < 4 and remaining <= 800:
                # 累计已达硬上限附近：停生成中间段，直接收束结局段
                checkpoint["budget_early_ending"] = {
                    "cumulative_words": cumulative, "hard_cap": hard_cap,
                    "skipped_from_segment": i}
                await db.log(
                    "short_story",
                    f"短故事累计 {cumulative} 字已达硬上限 {hard_cap} 字附近，"
                    "停止生成中间段，直接收束结局",
                    level="WARNING", project_id=story_id, task_id=task_id)
                for j in range(i, 4):
                    segments.setdefault(str(j), "")
                i = 4
                key = "4"
                if segments.get(key):
                    prev_tail = segments[key]
                    break
            # 本段有效目标：不突破累计硬上限，并为后续段留最低篇幅
            future_min = sum(max(300, int(outline[j]["target_words"] * 0.4))
                             for j in range(i + 1, 5))
            seg_target = int(outline[i]["target_words"])
            effective_target = min(
                seg_target, max(300, remaining - future_min)) if i < 4 \
                else min(seg_target, max(300, remaining))
            await set_story(progress={
                "stage": "generating",
                "percent": 10 + int(40 * len([v for v in segments.values() if v]) / 5),
                "segment_index": i,
                "segments_done": len([v for v in segments.values() if v]),
                "segments_total": 5, "cumulative_words": cumulative,
                "hard_word_cap": hard_cap})
            content, seg_attr = await segment_agent(
                db, story, outline, setting_card, i, prev_tail, task_id,
                target_override=effective_target)
            segments[key] = content
            segment_attributions[key] = seg_attr
            prev_tail = content
            checkpoint["segments"] = segments
            checkpoint["segment_attributions"] = segment_attributions
            checkpoint["stage"] = "generating"
            await save()
            await set_story(generation_segments=segments,
                            segment_attributions=segment_attributions,
                            generation_key=gen_key,
                            progress={"stage": "generating",
                                      "percent": 10 + int(40 * len(segments) / 5),
                                      "segment_index": i,
                                      "segments_done": len(segments),
                                      "segments_total": 5})
        text = "\n\n".join(normalize_paragraphs(segments[str(i)])
                           for i in range(5) if segments.get(str(i)))
        text, _capped = truncate_to_word_budget(
            text, hard_word_cap(target_words, story.get("target_tier")))
        ver_no = await _next_version_number(db, story_id)
        _draft_extra = {
            "segment_attributions": [segment_attributions.get(str(i))
                                     for i in range(5)],
            "model_attribution": merge_attributions(
                [a for a in segment_attributions.values() if a],
                agent="writer", task_type="chapter_draft",
                stage="short_story_segment")}
        ver = await _add_short_version(db, story_id, ver_no,
                                       story.get("title") or "", text,
                                       "draft", task_id, _draft_extra)
        if ver.get("content") != text:
            ver_no = await _next_version_number(db, story_id)
            ver = await _add_short_version(db, story_id, ver_no,
                                           story.get("title") or "", text,
                                           "draft", task_id, _draft_extra)
        checkpoint.update({"stage": "review", "current_content": ver["content"],
                           "current_title": ver.get("title") or story.get("title"),
                           "current_version_id": ver["_id"],
                           "current_version_number": int(ver["version_number"]),
                           "round": int(checkpoint.get("round") or 0),
                           "rework_count": int(checkpoint.get("rework_count") or 0)})
        await save()
        await set_story(status="reviewing", stage="reviewing", content=ver["content"],
                        actual_words=count_cjk_words(ver["content"]),
                        current_version_id=ver["_id"],
                        current_version_number=int(ver["version_number"]),
                        version_count=int(ver["version_number"]),
                        shingle_hashes=shingle_hashes(ver["content"]),
                        progress={"stage": "reviewing", "percent": 55,
                                  "segments_done": 5, "segments_total": 5})

    # ---------- 3. 三路审查 ↔ 返工 ----------
    while checkpoint.get("stage") in ("review", "revising"):
        await check_point()
        story = await db.col("short_stories").find_one({"_id": story_id})
        if checkpoint.get("stage") == "revising":
            rnd = int(checkpoint.get("rework_count") or 0) + 1
            revision = checkpoint.get("revision") or {}
            if revision.get("round") != rnd:
                revision = {"round": rnd, "segments": {},
                            "source_version_number":
                                checkpoint.get("current_version_number")}
                checkpoint["revision"] = revision
            rev_segments = dict(revision.get("segments") or {})
            source_parts = split_text_by_outline(
                checkpoint.get("current_content") or "", outline)
            await set_story(status="revising", stage="revising",
                            progress={"stage": "revising", "percent": 60,
                                      "round": rnd,
                                      "rework_count": rnd - 1,
                                      "segments_done": len(rev_segments),
                                      "segments_total": 5})
            fresh = await _refresh_task(db, task_id)
            if fresh.get("status") != "REVISING":
                await transition("REVISING", f"第{rnd}轮返工开始")
            prev_tail = ""
            _pending = checkpoint.get("pending_issues") or []
            _compress_only = bool(_pending) and all(
                x.get("type") == "超档" for x in _pending if isinstance(x, dict))
            for i in range(5):
                key = str(i)
                if rev_segments.get(key):
                    prev_tail = rev_segments[key]
                    continue
                if _compress_only and count_cjk_words(source_parts[i]) <= \
                        segment_hard_max(int(outline[i]["target_words"])):
                    # 超档压缩：未超段原样保留，只压缩超预算段
                    rev_segments[key] = source_parts[i]
                    prev_tail = source_parts[i]
                    revision["segments"] = rev_segments
                    checkpoint["revision"] = revision
                    await save()
                    continue
                await check_point()
                content, seg_attr = await revise_segment_agent(
                    db, story, outline, setting_card, i, source_parts[i],
                    checkpoint.get("pending_issues") or [], rnd,
                    prev_tail, task_id, checkpoint.get("current_content") or "")
                rev_segments[key] = content
                rev_attributions = dict(revision.get("segment_attributions") or {})
                rev_attributions[key] = seg_attr
                revision["segment_attributions"] = rev_attributions
                prev_tail = content
                revision["segments"] = rev_segments
                checkpoint["revision"] = revision
                await save()
                await set_story(progress={
                    "stage": "revising", "percent": 60 + int(15 * len(rev_segments) / 5),
                    "round": rnd, "segments_done": len(rev_segments),
                    "segments_total": 5})
            text = "\n\n".join(normalize_paragraphs(rev_segments[str(i)])
                               for i in range(5) if rev_segments.get(str(i)))
            text, _capped = truncate_to_word_budget(
                text, hard_word_cap(target_words, story.get("target_tier")))
            ver_no = await _next_version_number(db, story_id)
            _rev_attrs = revision.get("segment_attributions") or {}
            _rev_extra = {"round": rnd,
                          "segment_attributions": [_rev_attrs.get(str(i))
                                                   for i in range(5)],
                          "model_attribution": merge_attributions(
                              [a for a in _rev_attrs.values() if a],
                              agent="writer", task_type="chapter_revise",
                              stage="short_story_revise")}
            ver = await _add_short_version(
                db, story_id, ver_no, story.get("title") or "", text,
                "revision", task_id, _rev_extra)
            if ver.get("content") != text:
                ver_no = await _next_version_number(db, story_id)
                ver = await _add_short_version(
                    db, story_id, ver_no, story.get("title") or "", text,
                    "revision", task_id, _rev_extra)
            checkpoint.update({
                "stage": "review", "current_content": ver["content"],
                "current_version_id": ver["_id"],
                "current_version_number": int(ver["version_number"]),
                "rework_count": rnd, "pending_issues": [], "revision": {}})
            await save()
            await set_story(status="reviewing", stage="reviewing", content=ver["content"],
                            actual_words=count_cjk_words(ver["content"]),
                            current_version_id=ver["_id"],
                            current_version_number=int(ver["version_number"]),
                            version_count=int(ver["version_number"]),
                            shingle_hashes=shingle_hashes(ver["content"]),
                            # 回写分段：新任务续跑时按最新返工稿重组，避免打回初稿
                            generation_segments={
                                str(i): rev_segments[str(i)]
                                for i in range(5)},
                            generation_key=gen_key)
            await transition("RUNNING", f"第{rnd}轮返工完成，重新进入审查",
                             rework_count=rnd)
            continue

        # 本轮审查（每轮重读设置）
        settings = await db.get_settings()
        if not task.get("max_rework_explicit"):
            max_rework = int(settings.get("max_rework_rounds", 3))
        # 短故事投稿线88（short_story_pass_score），不用长篇85口径
        pass_score = float(settings.get("short_story_pass_score",
                                        SHORT_STORY_PASS_SCORE))
        text = checkpoint.get("current_content") or ""
        ver_no = int(checkpoint.get("current_version_number") or 1)
        _over = over_tier_issue(count_cjk_words(text), target_words,
                                story.get("target_tier"))
        if _over and checkpoint.get("compressed_for_version") != ver_no:
            # 超档确定性 major 在审查前拦截：先按段压缩到档位内再审查，
            # 不对超长稿跑三路分片审查烧调用预算
            checkpoint["compressed_for_version"] = ver_no
            checkpoint.update({"stage": "revising",
                               "pending_issues": [_over]})
            await save()
            await set_story(
                status="revising", stage="revising",
                progress={"stage": "revising", "percent": 58,
                          "message": _over["evidence"] + "，先压缩到档位内再审查"})
            await transition("REVISING",
                             "超档拦截：先按段压缩到档位内再审查（不整篇重写）")
            continue
        round_no = int(checkpoint.get("round") or 0) + 1
        await set_story(status="reviewing", stage="reviewing",
                        progress={"stage": "reviewing", "percent": 55,
                                  "round": round_no,
                                  "rework_count": int(checkpoint.get("rework_count") or 0),
                                  "segments_done": 5, "segments_total": 5})
        fresh = await _refresh_task(db, task_id)
        if fresh.get("status") != "REVIEWING":
            await transition("REVIEWING", f"第{round_no}轮审查开始")
        protected = [c["name"] for c in (setting_card or {}).get("characters", [])
                     if c.get("name")]
        heur = checks.quality_heuristics(
            text, word_count_min=max(SIGNING_MIN_WORDS,
                                     int(target_words * 0.90)),
            word_count_max=target_words,
            word_count_tolerance_ratio=float(
                settings.get("word_count_tolerance_ratio") or 1.15),
            protected_terms=protected)
        short_issues = checks.short_story_checks(text, outline, target_words)
        _over_now = over_tier_issue(count_cjk_words(text), target_words,
                                    story.get("target_tier"))
        if _over_now:
            short_issues = short_issues + [_over_now]
        det_issues = _dedupe_det(heur["issues"] + short_issues)
        for di in det_issues:
            di.setdefault("evidence_verified", True)
            di.setdefault("source", "deterministic")
        orig = await _originality_for_short(db, story, text, settings)
        for d in heur["duplicate_paragraphs"]:
            orig["issues"].append({
                "type": "短故事库重复", "severity": "major",
                "evidence": d["evidence"], "evidence_verified": True,
                "source": "deterministic",
                "suggestion": "删除或改写重复段落（重复可能取消激励）"})
        pre_hits = checks.compliance_prefilter(text)

        q_res, o_res, c_res = await asyncio.gather(
            quality_review_short(db, story, outline, setting_card, text,
                                 task_id=task_id, round_no=round_no,
                                 version_number=ver_no),
            originality_review_short(db, story, outline, setting_card, text,
                                     task_id=task_id, round_no=round_no,
                                     version_number=ver_no,
                                     compare_docs=orig["compare_docs"]),
            compliance_review_short(db, story, outline, setting_card, text,
                                    task_id=task_id, round_no=round_no,
                                    version_number=ver_no,
                                    prefilter_hits=pre_hits),
            return_exceptions=True)
        leg_errors = []
        for name, res in (("质量审查", q_res), ("原创性审查", o_res),
                          ("合规审查", c_res)):
            if isinstance(res, Exception):
                leg_errors.append(f"{name}失败：{res}")
        if leg_errors:
            # 确定性结果不丢：落一条 deterministic_only 审查记录后抛错重试
            entry = {"task_id": task_id, "round": round_no,
                     "version_number": ver_no, "source": "deterministic_only",
                     "passed": False, "deterministic_issues": det_issues,
                     "errors": leg_errors, "created_at": now()}
            reviews = [r for r in (story.get("reviews") or [])
                       if not (r.get("task_id") == task_id
                               and r.get("round") == round_no
                               and r.get("version_number") == ver_no)]
            reviews.append(normalize_review_entry(entry))
            await set_story(reviews=reviews)
            checkpoint["round"] = round_no
            await save()
            raise LLMError("；".join(leg_errors))

        q, o, c = q_res, o_res, c_res
        issues = checks.merge_issues(
            det_issues, checks.verify_evidence(q["issues"], text))
        q_eval = evaluate_quality(
            scores=q["scores"], total=q["llm_total"], pass_score=pass_score,
            issues=issues, det_issues=det_issues,
            dimension_floor=float(settings.get("quality_dimension_floor", 50)
                                  if settings.get("quality_dimension_floor")
                                  is not None else 50))
        q_passed = q_eval["passed"]
        if q_passed:
            issues = downgrade_passed_majors(issues, det_issues)
        o_issues = checks.merge_issues(
            orig["issues"], checks.verify_evidence(o["issues"], text))
        o_passed = evaluate_originality(
            risk_level=o.get("risk_level", "低"), issues=o_issues,
            internal_max_score=orig["story_similarity"]["max_score"],
            cross_max_score=orig["chapter_similarity"]["max_score"],
            internal_threshold=float(
                settings.get("originality_internal_threshold", 0.55)),
            cross_threshold=float(
                settings.get("originality_cross_threshold", 0.55)))["passed"]
        violations = checks.merge_issues(
            checks.verify_evidence(c["violations"], text), pre_hits)
        # 防误杀：合规红线只认有证据 major/critical 或风险高；
        # evidence_verified=false 的 major 与模型自报 passed=false
        # 单独出现不淘汰（与长篇一票否决口径的差异在此明示）。
        c_hard = checks.normalize_risk(c.get("risk_level")) == "高" \
            or any(v.get("severity") in ("critical", "major")
                   and v.get("evidence_verified") is not False
                   for v in violations if v not in pre_hits)
        c_passed = not c_hard
        metrics = compute_quality_metrics(
            text, outline, q["scores"], det_issues,
            all_issues=issues, originality_issues=o_issues,
            violations=violations, target_tier=story.get("target_tier"),
            target_words=target_words, compliance_passed=c_passed,
            originality_passed=o_passed, pass_score=pass_score)
        submission_passed = metrics["passed_submission_line"]
        checkpoint["round"] = round_no
        crit_count = sum(1 for i in issues + o_issues + violations
                         if i.get("severity") == "critical"
                         and i.get("evidence_verified") is not False)
        candidates = [x for x in checkpoint.get("review_candidates", [])
                      if x.get("version_number") != ver_no]
        candidates.append({
            "version_number": ver_no,
            "version_id": checkpoint.get("current_version_id"),
            "title": story.get("title"), "total": q["llm_total"],
            "scores": q["scores"], "critical_count": crit_count,
            "continuity_major_count": q_eval["continuity_major_count"],
            "quality_passed": q_passed, "originality_passed": o_passed,
            "compliance_passed": c_passed,
            "submission_passed": submission_passed,
            "metrics": metrics,
            "selection_score": round(metrics["score"]
                                         - 5 * len(metrics["elimination_reasons"]), 1),
            "issues": issues, "originality_issues": o_issues,
            "violations": violations, "round": round_no})
        checkpoint["review_candidates"] = candidates
        review_entry = {
            "task_id": task_id, "round": round_no, "version_number": ver_no,
            "source": "llm+deterministic",
            "passed": bool(q_passed and o_passed and c_passed
                           and submission_passed),
            "quality": {"scores": q["scores"], "total": q["llm_total"],
                        "passed": q_passed, "issues": issues,
                        "deterministic_issues": det_issues,
                        "summary": q["summary"],
                        "model_attribution": q.get("model_attribution"),
                        "continuity_major_count":
                            q_eval["continuity_major_count"]},
            "originality": {"risk_level": o.get("risk_level"),
                            "passed": o_passed, "issues": o_issues,
                            "similarities": o.get("similarities", []),
                            "story_similarity": orig["story_similarity"],
                            "chapter_similarity": orig["chapter_similarity"],
                            "model_attribution": o.get("model_attribution"),
                            "summary": o["summary"]},
            "compliance": {"passed": c_passed,
                           "risk_level": c.get("risk_level"),
                           "model_attribution": c.get("model_attribution"),
                           "violations": violations, "summary": c["summary"]},
            "metrics": metrics,
            "submission_quality": metrics,
            "created_at": now(),
        }
        reviews = [r for r in (story.get("reviews") or [])
                   if not (r.get("task_id") == task_id
                           and r.get("round") == round_no
                           and r.get("version_number") == ver_no)]
        reviews.append(normalize_review_entry(review_entry))
        await set_story(reviews=reviews, submission_quality=metrics)
        await save()

        all_passed = q_passed and o_passed and c_passed and submission_passed
        auto_selected = None
        if not all_passed:
            rework_done = int(checkpoint.get("rework_count") or 0)
            _limit = int(settings.get("max_llm_calls_per_task") or 0)
            if _limit > 0 and rework_done < max_rework:
                _used = await db.col("model_usage").count_documents(
                    {"task_id": task_id})
                _need_next = 5 + 3 * review_chunk_count(
                    hard_word_cap(target_words, story.get("target_tier")))
                if _used + _need_next > _limit:
                    # 剩余预算不够一轮返工+复审：按返工耗尽选优/淘汰收尾，
                    # 保留已生成版本，不烧到调用上限才失败
                    await db.log(
                        "short_story",
                        f"剩余调用预算不足（已用{_used}/{_limit}次，"
                        f"下一轮约需{_need_next}次），按返工耗尽收尾",
                        level="WARNING", project_id=story_id, task_id=task_id)
                    max_rework = rework_done
            if rework_done < max_rework:
                pending = issues + o_issues + violations
                if not submission_passed:
                    pending = pending + [{
                        "type": "投稿质量", "category": "short_story",
                        "severity": "major", "evidence_verified": True,
                        "evidence": (f"投稿质量分 {metrics['score']} / "
                                     f"严格审核总分 {metrics['review_total']}，"
                                     f"投稿线 {pass_score}；"
                                     + "；".join(r["label"] for r in
                                                 metrics["elimination_reasons"])),
                        "location": "全篇",
                        "suggestion": "优先补开篇吸引力、冲突清晰度、反转合理性、"
                                      "结局情绪兑现并删重复注水"}]
                checkpoint.update({"stage": "revising",
                                   "pending_issues": pending})
                await save()
                await transition(
                    "REVISING",
                    f"第{round_no}轮审查未通过（质量{q['llm_total']}，"
                    f"投稿质量分{metrics['submission_score']}，原创{o_passed}，"
                    f"合规{c_passed}），进入第{rework_done + 1}轮返工")
                continue
            # 贴线润色：返工耗尽后选优稿在86-88且无硬伤，自动多润色
            # 一轮选优（只跑一次）；润色后达88进投稿包，仍不达再淘汰。
            _best_pre = select_best_candidate(candidates)
            _best_metrics = _best_pre.get("metrics") or {}
            if not checkpoint.get("near_line_polish_done") \
                    and is_near_line_polish(_best_metrics, pass_score) \
                    and _best_pre.get("originality_passed", True) \
                    and _best_pre.get("compliance_passed", True) \
                    and not _best_pre.get("critical_count") \
                    and not _best_pre.get("continuity_major_count"):
                _limit = int(settings.get("max_llm_calls_per_task") or 0)
                _budget_ok = True
                if _limit > 0:
                    _used = await db.col("model_usage").count_documents(
                        {"task_id": task_id})
                    _need = 5 + 3 * review_chunk_count(
                        hard_word_cap(target_words,
                                      story.get("target_tier")))
                    _budget_ok = _used + _need <= _limit
                if _budget_ok:
                    _bver = await db.col("short_story_versions").find_one(
                        {"story_id": story_id,
                         "version_number": _best_pre["version_number"]})
                    if _bver and _bver.get("content"):
                        checkpoint.update({
                            "near_line_polish_done": True,
                            "stage": "revising",
                            "current_content": _bver["content"],
                            "current_version_id": _bver["_id"],
                            "current_version_number":
                                int(_best_pre["version_number"]),
                            "pending_issues": [{
                                "type": "贴线润色", "category": "short_story",
                                "severity": "major",
                                "evidence_verified": True,
                                "evidence": (
                                    f"投稿质量分 {_best_metrics.get('score')} / "
                                    f"严格审核总分 {_best_metrics.get('review_total')}，"
                                    f"在贴线区86-{pass_score:g}，自动多润色一轮"),
                                "location": "全篇",
                                "suggestion": "只做润色提升：强化开篇钩子、冲突"
                                              "清晰度、反转合理性与结局情绪兑现，"
                                              "删重复注水，不改剧情走向与字数档位"}]})
                        await save()
                        await db.log(
                            "short_story",
                            f"短故事贴线（{_best_metrics.get('score')}分，"
                            f"投稿线{pass_score:g}），自动多润色一轮选优",
                            project_id=story_id, task_id=task_id)
                        await transition(
                            "REVISING",
                            "贴线自动多润色一轮（86-88选优，不直接淘汰）")
                        continue
            # 返工耗尽：多指标自动选优；选优后仍低于投稿线→淘汰不凑数
            best = select_best_candidate(candidates)
            bver = await db.col("short_story_versions").find_one(
                {"story_id": story_id,
                 "version_number": best["version_number"]})
            if bver:
                text = bver.get("content") or text
                checkpoint["current_version_id"] = bver["_id"]
            ver_no = int(best["version_number"])
            issues = best.get("issues") or issues
            metrics = best.get("metrics") or metrics
            risk_flags = []
            if best.get("critical_count"):
                risk_flags.append(f"含 {best['critical_count']} 条 critical 自动放行")
            if best.get("continuity_major_count"):
                risk_flags.append(
                    f"含 {best['continuity_major_count']} 条连续性 major 自动放行")
            if not best.get("compliance_passed"):
                risk_flags.append("合规未通过（平台红线）：阻断投稿包，"
                                  "须改稿复审通过后才能投稿")
            if not best.get("quality_passed"):
                risk_flags.append(f"质量分 {best.get('total')} 未达标自动放行")
            if not best.get("originality_passed"):
                risk_flags.append("原创性未通过自动放行")
            auto_selected = {
                "version_number": ver_no, "total": best.get("total"),
                "selection_score": best.get("selection_score"),
                "metrics": metrics,
                "critical_count": best.get("critical_count"),
                "continuity_major_count":
                    best.get("continuity_major_count"),
                "rework_rounds": rework_done, "risk_flags": risk_flags,
                "reason": "返工上限多指标自动选优", "at": now()}
            checkpoint.update({"auto_selected": auto_selected,
                               "current_content": text,
                               "current_version_number": ver_no})
            if not metrics.get("passed_submission_line"):
                # 淘汰：保留正文/版本/审查留痕，不进 ready 投稿包
                checkpoint["stage"] = "eliminated"
                result = {"story_id": story_id, "status": "eliminated",
                          "version_number": ver_no,
                          "submission_score": metrics.get("submission_score"),
                          "auto_selected": auto_selected}
                await save(result=result)
                story_now = await db.col("short_stories").find_one(
                    {"_id": story_id})
                if not story_now:
                    raise LeaseLost("短故事已被删除，旧执行体中止")
                pkg = build_submission_package(
                    {**story_now, "status": "eliminated",
                     "submission_quality": metrics,
                     "auto_selected": auto_selected,
                     "risk_flags": risk_flags}, text, pass_score=pass_score)
                await set_story(
                    status="eliminated", stage="eliminated", content=text,
                    elimination={
                        "reasons": metrics.get("elimination_reasons") or [],
                        "score": metrics.get("score"),
                        "review_total": metrics.get("review_total"),
                        "pass_score": pass_score,
                        "dimension_floor": KEY_DIMENSION_FLOOR,
                        "dimensions": metrics.get("dimensions"),
                        "version_number": ver_no, "at": now(),
                        "note": "返工耗尽仍未达投稿线88，淘汰/不建议投稿，"
                                "不进投稿包ready"},
                    actual_words=count_cjk_words(text),
                    current_version_id=checkpoint.get("current_version_id"),
                    current_version_number=ver_no, version_count=ver_no,
                    shingle_hashes=shingle_hashes(text),
                    auto_selected=auto_selected, risk_flags=risk_flags,
                    submission_quality=metrics, submission_package=pkg,
                    active_task_id=None, ready_at=now(),
                    generation_segments={}, generation_key=None,
                    progress={"stage": "eliminated", "percent": 100,
                              "round": round_no,
                              "submission_score":
                                  metrics.get("submission_score")})
                await db.log(
                    "short_story",
                    f"短故事《{story.get('title')}》投稿质量分 "
                    f"{metrics.get('submission_score')} 低于投稿线 "
                    f"{pass_score}，返工耗尽标记淘汰/不建议投稿",
                    level="WARNING", project_id=story_id, task_id=task_id)
                await transition(
                    "APPROVED",
                    f"返工耗尽多指标选优后投稿质量分"
                    f"{metrics.get('submission_score')}仍低于投稿线，"
                    "标记淘汰/不建议投稿")
                return result
            q_passed = o_passed = c_passed = submission_passed = True

        # ---------- 4. 校对修正 → ready + 投稿包 ----------
        await set_story(stage="proofreading",
                        progress={"stage": "proofreading", "percent": 90,
                                  "round": round_no})
        typo_issues = [i for i in issues if checks.is_typo_issue(i)]
        typo_applied, typo_unresolved = [], []
        if typo_issues:
            new_text, applied, skipped = checks.apply_typo_fixes(
                text, typo_issues, protected_terms=protected)
            if applied:
                old_hard = {(i.get("type"), str(i.get("evidence"))[:60])
                            for i in det_issues
                            if i.get("severity") in ("critical", "major")}
                new_heur = checks.quality_heuristics(
                    new_text,
                    word_count_min=max(SIGNING_MIN_WORDS,
                                       int(target_words * 0.90)),
                    word_count_max=target_words,
                    protected_terms=protected)
                new_short = checks.short_story_checks(
                    new_text, outline, target_words)
                new_hard = [i for i in new_heur["issues"] + new_short
                            if i.get("severity") in ("critical", "major")
                            and (i.get("type"),
                                 str(i.get("evidence"))[:60]) not in old_hard]
                old_hits = {(h.get("category"),
                             str(h.get("evidence"))[:60]) for h in pre_hits}
                new_hits = [h for h in checks.compliance_prefilter(new_text)
                            if (h.get("category"),
                                str(h.get("evidence"))[:60]) not in old_hits]
                if new_hard or new_hits:
                    typo_unresolved = skipped + [{
                        "original": a["original"],
                        "replacement": a["replacement"],
                        "reason": "自动修正会引入新的确定性/合规问题，未自动修正"} 
                        for a in applied]
                else:
                    new_ver_no = await _next_version_number(db, story_id)
                    ver = await _add_short_version(
                        db, story_id, new_ver_no, story.get("title") or "",
                        new_text, "typo_correction", task_id,
                        {"typo_corrections": applied,
                         "typo_unresolved": skipped,
                         "model_attribution": q.get("model_attribution"),
                         "proofread_by": "质量审查模型提出错别字、系统确定性替换",
                         "source_version": ver_no})
                    if ver.get("content") == new_text:
                        text = new_text
                        ver_no = int(ver["version_number"])
                        checkpoint["current_version_id"] = ver["_id"]
                        typo_applied, typo_unresolved = applied, skipped
                    else:
                        typo_unresolved = skipped + [{
                            "reason": "校对版本落库冲突，未自动修正，需人工校对"}]
            else:
                typo_unresolved = skipped
        checkpoint.update({"stage": "done", "current_content": text,
                           "current_version_number": ver_no,
                           "typo_corrections": typo_applied,
                           "typo_unresolved": typo_unresolved})
        result = {"story_id": story_id, "status": "ready",
                  "version_number": ver_no,
                  "actual_words": count_cjk_words(text),
                  "submission_score": metrics.get("submission_score"),
                  "auto_selected": auto_selected}
        await save(result=result)
        story_now = await db.col("short_stories").find_one({"_id": story_id})
        if not story_now:
            raise LeaseLost("短故事已被删除，旧执行体中止")
        risk_flags = (auto_selected or {}).get("risk_flags") or []
        pkg = build_submission_package(
            {**story_now, "status": "ready",
             "current_version_number": ver_no,
             "submission_quality": metrics,
             "auto_selected": auto_selected, "risk_flags": risk_flags,
             "typo_unresolved": typo_unresolved}, text, pass_score=pass_score)
        await set_story(
            status="ready", stage="submission_package", content=text,
            actual_words=count_cjk_words(text),
            current_version_id=checkpoint.get("current_version_id"),
            current_version_number=ver_no, version_count=ver_no,
            shingle_hashes=shingle_hashes(text),
            auto_selected=auto_selected, risk_flags=risk_flags,
            submission_quality=metrics, submission_package=pkg,
            typo_corrections=typo_applied, typo_unresolved=typo_unresolved,
            active_task_id=None, ready_at=now(), error=None,
            generation_segments={}, generation_key=None,
            progress={"stage": "submission_package", "percent": 100,
                      "round": round_no,
                      "segments_done": 5, "segments_total": 5,
                      "submission_score": metrics.get("submission_score")})
        await db.log("short_story",
                     f"短故事《{story.get('title')}》生成完成："
                     f"{count_cjk_words(text)}字，投稿质量分"
                     f"{metrics.get('submission_score')}",
                     project_id=story_id, task_id=task_id)
        await transition(
            "APPROVED",
            f"短故事生成完成并进入 ready（投稿质量分"
            f"{metrics.get('submission_score')}）"
            + ("；返工上限多指标自动选优" if auto_selected else ""))
        return result
    raise LLMError("短故事管线状态异常，未进入审查循环")
