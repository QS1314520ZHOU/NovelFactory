"""确定性检查（不依赖模型）：字数、重复段落/句子、人物状态矛盾、时间线冲突、原创性相似度、合规词表。"""
from __future__ import annotations

import re

from .utils import (containment, count_cjk_words, duplicate_paragraphs, language_profile,
                    repeated_sentences, shingle_hashes, shingles, split_paragraphs)

# 仅作初筛的显式违规词表（命中后交由合规 Agent 复核，不自动判定）
COMPLIANCE_TERMS = [
    "制毒", "贩毒", "恐怖袭击", "爆炸物制作", "邪教仪式", "自杀教程",
    "儿童色情", "未成年人性", "强奸", "拐卖儿童", "器官买卖教程",
    "诈骗教程", "洗钱教程", "黑客攻击教程", "制造枪支",
]


def check_opening_completeness(text: str) -> list[dict]:
    """正文首尾完整性确定性检查：防首句残缺（如少字成「班了。」）被放行发布。

    强信号（major，确定性硬伤会触发返工）：
    - 以闭合标点开头（。”’」』）】》或句读标点），明显是前文被截断的残片；
    - 首句极短（<=3 个汉字）以句号收尾且同段紧跟引号对话——孤立残句，
      如「班了。\"林知遥站起身……\"」；正常短开篇通常独立成段或后接叙述，
      不在此列（独立成段的「下班了。」不报）。
    弱信号（minor）：首段引号不配对、章末以逗号/顿号等未完标点收尾（疑似截断）。
    """
    issues: list[dict] = []
    body = (text or "").strip()
    if not body:
        return issues
    first_para = re.split(r"\n\s*\n", body, maxsplit=1)[0].strip()
    head = first_para[:60]
    if body[0] in "。”’」』）】》〉。！？；：、,.!?;:)":
        issues.append({"type": "内容完整性", "severity": "major",
                       "evidence": head, "location": "正文开头",
                       "suggestion": "正文以闭合标点开头，疑似首句残缺/少字，请补全完整首句"})
        return issues
    m = re.match(r"^([^\n。！？]{1,12})。([\"“「『])", first_para)
    if m:
        frag = re.sub(r"[\s\"“”「」『』]", "", m.group(1))
        cjk = len(re.findall(r"[一-鿿]", frag))
        if 0 < cjk <= 3 and len(frag) <= 4:
            issues.append({"type": "内容完整性", "severity": "major",
                           "evidence": head, "location": "正文开头",
                           "suggestion": "首句过短且紧跟引号对话，疑似首句残缺/少字（如「班了。」应为「下班了。」），请核查并补全完整首句"})
    # 首段引号配对（中文引号）：闭引号多于开引号说明开头可能丢了对话前半
    if first_para.count("”") > first_para.count("“") or \
            first_para.count("」") > first_para.count("「"):
        issues.append({"type": "内容完整性", "severity": "minor",
                       "evidence": head, "location": "正文开头",
                       "suggestion": "首段引号不配对，请核查开头对话是否残缺"})
    if body[-1] in "，、；：,":
        issues.append({"type": "内容完整性", "severity": "minor",
                       "evidence": body[-60:], "location": "正文结尾",
                       "suggestion": "正文以未完标点收尾，疑似结尾截断，请补全结尾"})
    return issues


def quality_heuristics(text: str, *, word_count_min: int = 2000, word_count_max: int = 0,
                       word_count_tolerance_ratio: float = 1.15) -> dict:
    wc = count_cjk_words(text)
    dup_paras = duplicate_paragraphs(text)
    rep_sents = repeated_sentences(text)
    profile = language_profile(text)
    issues: list[dict] = check_opening_completeness(text)
    if wc < word_count_min:
        issues.append({"type": "内容完整性", "severity": "major",
                       "evidence": f"全章仅 {wc} 字（要求不少于 {word_count_min} 字）",
                       "location": "全章", "suggestion": "扩展场景细节与冲突推进，补足篇幅"})
    if word_count_max and wc > word_count_max:
        ratio = max(1.0, float(word_count_tolerance_ratio or 1.0))
        tolerated = int(word_count_max * ratio)
        if wc <= tolerated:
            # 容忍带内只作建议：不阻断通过、不触发返工（防略超字数反复返工越改越长）
            issues.append({"type": "内容完整性", "severity": "minor",
                           "evidence": f"全章 {wc} 字，略超目标上限 {word_count_max} 字（容忍上限 {tolerated} 字）",
                           "location": "全章",
                           "suggestion": "字数在容忍范围内，可不返工；后续章节尽量控制在目标上限内"})
        else:
            issues.append({"type": "内容完整性", "severity": "major",
                           "evidence": f"全章 {wc} 字（目标不多于 {word_count_max} 字，容忍上限 {tolerated} 字）",
                           "location": "全章", "suggestion": "删减冗余描写与重复信息，压缩到字数容忍上限内"})
    for d in dup_paras[:5]:
        issues.append({"type": "重复表达", "severity": "major",
                       "evidence": d["evidence"], "location": f"第{d['duplicate_paragraph']}段（与第{d['first_paragraph']}段重复，相似度 {d['similarity']}）",
                       "suggestion": "删除重复段落或改写为新的信息/冲突推进"})
    for s in rep_sents[:5]:
        issues.append({"type": "重复表达", "severity": "minor",
                       "evidence": s["sentence"], "location": "全章",
                       "suggestion": f"该句重复出现 {s['count']} 次，请改写或删除"})
    paras = split_paragraphs(text)
    # 段落过长：粘贴到平台成大坨、手机阅读差。单段 >800 或平均段长 >300
    # 判 major 触发返工分段；500-800 只记 minor，不误伤正常长段。
    huge_paras = [i + 1 for i, p in enumerate(paras) if len(p) > 800]
    long_paras = [i + 1 for i, p in enumerate(paras) if 500 < len(p) <= 800]
    avg_para = profile["avg_paragraph_len"]
    if huge_paras or (wc >= 2000 and avg_para > 300):
        ev = (f"第 {huge_paras[:3]} 段单段超过 800 字" if huge_paras
              else f"全章平均段长 {avg_para} 字、仅 {len(paras)} 段，段落过长")
        issues.append({"type": "章节结构", "severity": "major",
                       "evidence": ev, "location": "段落结构",
                       "suggestion": "重新分段：每段 1-3 句、通常不超过 200 字，对白独立成段，段间空行分隔"})
    elif long_paras:
        issues.append({"type": "章节结构", "severity": "minor",
                       "evidence": f"第 {long_paras[:3]} 段单段超过 500 字", "location": "段落结构",
                       "suggestion": "拆分为更易读的段落，对白独立成段"})
    if profile["dialogue_count"] == 0:
        issues.append({"type": "人物表现", "severity": "minor", "evidence": "全章没有人物对话",
                       "location": "全章", "suggestion": "增加符合人物身份的对话场景"})
    return {"word_count": wc, "duplicate_paragraphs": dup_paras, "repeated_sentences": rep_sents,
            "profile": profile, "issues": issues}


def check_duplicate_opening(text: str, prev_text: str) -> list[dict]:
    """与上一章开头/结尾过度雷同检测。"""
    issues = []
    cur_p = split_paragraphs(text)
    prev_p = split_paragraphs(prev_text or "")
    if cur_p and prev_p:
        a = shingles(cur_p[0], 6)
        b = shingles(prev_p[0], 6)
        sim = containment(a, b)
        if sim >= 0.5:
            issues.append({"type": "重复表达", "severity": "major",
                           "evidence": f"本章开头「{cur_p[0][:40]}」与上一章开头高度相似（{round(sim, 2)}）",
                           "location": "第1段", "suggestion": "更换开头方式与切入场景"})
    if len(cur_p) > 2 and len(prev_p) > 2:
        a = shingles(cur_p[-1], 6)
        b = shingles(prev_p[-1], 6)
        sim = containment(a, b)
        if sim >= 0.5:
            issues.append({"type": "重复表达", "severity": "minor",
                           "evidence": f"本章结尾「{cur_p[-1][:40]}」与上一章结尾高度相似（{round(sim, 2)}）",
                           "location": "最后一段", "suggestion": "更换结尾钩子"})
    return issues


def detect_contradictions(text: str, ctx: dict) -> list[dict]:
    """针对人物当前状态、世界观规则做确定性矛盾筛查。"""
    issues: list[dict] = []
    characters = {c["name"]: c for c in ctx.get("characters", [])}
    # 1) 已死亡/昏迷/重伤/被囚禁的人物不应无解释地正常行动或说话
    for name, c in characters.items():
        state = f"{c.get('condition', '')} {c.get('state_summary', '')}"
        quotes = re.findall(r"[“\"]([^”\"]{2,80})[”\"]", text)
        speaks = any(name in q for q in quotes)
        # 也检测 "名字说道/笑道/喊道" 等直接动作
        acts = bool(re.search(rf"{re.escape(name)}[^。！？\n]{{0,12}}(说|道|笑|喊|问|答|站|走|跑|冲|抬手|点头|摇头)", text))
        if re.search(r"死亡|已死|阵亡|身亡", state):
            if speaks or acts:
                ev = next((s for s in re.split(r"[。！？\n]+", text) if name in s), name)[:100]
                issues.append({"type": "人物一致性", "severity": "critical",
                               "evidence": ev, "location": f"涉及人物「{name}」的段落",
                               "suggestion": f"{name} 当前状态为「{c.get('condition')}」，不应直接出场说话或行动；如为回忆/幻象需明确标注"})
        elif re.search(r"昏迷|重伤|瘫痪|被囚|关押|失踪", state):
            if acts and not re.search(r"醒|苏醒|挣脱|逃|被扶|搀|抬|背|抱|推着|轮椅", text):
                ev = next((s for s in re.split(r"[。！？\n]+", text) if name in s), name)[:100]
                issues.append({"type": "人物一致性", "severity": "major",
                               "evidence": ev, "location": f"涉及人物「{name}」的段落",
                               "suggestion": f"{name} 当前状态为「{c.get('condition')}」，出场行动需交代原因或过渡"})
    # 2) 时间线冲突：文中出现与已记录时间锚点矛盾的绝对时间
    timeline = ctx.get("facts", [])
    anchors = []
    for f in timeline:
        m = re.search(r"第([一二三四五六七八九十百\d]+)天", f)
        if m:
            anchors.append(m.group(0))
    if anchors:
        latest = anchors[-1]
        mentioned = set(re.findall(r"第([一二三四五六七八九十百\d]+)天", text))
        if mentioned and latest not in mentioned:
            # 仅当明确写“第X天”且与最新锚点不一致时提示
            for mm in mentioned:
                # 仅提示：闪回/倒叙写“第X天”是正常叙事，不单独触发返工
                issues.append({"type": "时间线矛盾", "severity": "minor",
                               "evidence": f"正文写「第{mm}天」，而前文时间线已推进到「{latest}」",
                               "location": "正文时间描述", "suggestion": "核对时间线，统一为最新时间锚点或补充倒叙说明"})
    return issues


def compliance_prefilter(text: str) -> list[dict]:
    hits = []
    for term in COMPLIANCE_TERMS:
        idx = text.find(term)
        if idx >= 0:
            start = max(0, idx - 20)
            # 初筛只提示（minor），不单独触发隔离；最终以合规 Agent 判定为准
            hits.append({"category": "平台内容要求", "severity": "minor",
                         "evidence": text[start:idx + len(term) + 20], "reason": f"命中高风险词「{term}」",
                         "suggestion": "请人工复核该情节是否属于违规内容描写，必要时删除或改写"})
    return hits


def originality_similarity(text: str, compare_docs: list[dict],
                           current_hashes: list[int] | None = None) -> dict:
    """与候选章节计算 8-gram 片段重合度。

    compare_docs 应为按 shingle_hashes 索引筛出的候选（带预计算哈希，
    不含正文）；无哈希时回退到对 content 现算（兼容旧数据/单测）。
    """
    sh = set(current_hashes) if current_hashes is not None else set(shingle_hashes(text, 8))
    results = []
    for d in compare_docs:
        if d.get("overlap_count") is not None:
            # 聚合层已算交集大小：c=交集/本章，j=交集/对方，与 containment 等价
            inter = int(d["overlap_count"])
            c = inter / len(sh) if sh else 0.0
            j = inter / int(d["hash_count"]) if d.get("hash_count") else 0.0
        elif d.get("shingle_hashes") is not None:
            other = set(d["shingle_hashes"])
            c = containment(sh, other)
            j = containment(other, sh)
        else:
            other = set(shingle_hashes(d.get("content", ""), 8))
            c = containment(sh, other)
            j = containment(other, sh)
        results.append({"chapter_id": d.get("chapter_id"), "project_id": d.get("project_id"),
                        "chapter_number": d.get("chapter_number"), "title": d.get("title", ""),
                        "overlap": round(c, 3), "contained_in_other": round(j, 3),
                        "score": round(max(c, j), 3)})
    results.sort(key=lambda r: r["score"], reverse=True)
    return {"compared": len(compare_docs), "top": results[:5],
            "max_score": results[0]["score"] if results else 0.0}


def merge_issues(*lists: list[dict]) -> list[dict]:
    out = []
    seen = set()
    for lst in lists:
        for it in lst or []:
            key = (it.get("type"), str(it.get("evidence"))[:40], it.get("location"))
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
    return out


_SEVERITY_MAP = {"critical": "critical", "major": "major", "minor": "minor",
                 "high": "major", "medium": "minor", "low": "minor",
                 "严重": "critical", "高": "major", "中": "minor", "低": "minor"}


def normalize_severity(value) -> str:
    """模型 severity 输出归一化：大小写/同义词统一，未知按 minor。"""
    return _SEVERITY_MAP.get(str(value or "").strip().lower(), "minor")


def normalize_issues(issues) -> list[dict]:
    out = []
    for it in issues or []:
        if isinstance(it, dict):
            it = {**it, "severity": normalize_severity(it.get("severity"))}
            out.append(it)
    return out
