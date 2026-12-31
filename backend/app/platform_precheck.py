"""平台签约/投稿前预检（确定性，不调用模型）。

背景：长篇签约申请、短故事发布均被平台以「不符合平台质量要求」拒绝。
平台不给具体原因，本模块只做可复现的文本信号检测：AI 味/模板化、
开篇钩子与冲突、结构雷同。结论是风险提示，不承诺过审——
预检绿灯不等于平台一定通过，红灯是明确信号先改再投，别浪费机会。
"""
import math
import re
from collections import Counter

# AI 套话/模板词：高频出现是模板化强信号（单个出现不算，算密度）
CLICHE_WORDS = [
    "不禁", "不由得", "心中一震", "心中暗道", "嘴角微微上扬", "嘴角勾起",
    "眼中闪过一丝", "眼神中闪过", "深吸一口气", "缓缓开口", "淡淡地说道",
    "冷冷地说道", "沉声说道", "微微一笑", "点了点头", "摇了摇头",
    "就在这时", "就在此时", "话音刚落", "与此同时", "紧接着", "下一刻",
    "刹那间", "一瞬间", "仿佛", "宛如", "犹如", "似乎", "不由自主",
    "情不自禁", "暗自思忖", "若有所思", "意味深长", "意味深长地",
    "波澜不惊", "古井无波", "面无表情", "面色一变", "脸色一变",
    "瞳孔一缩", "眉头一皱", "眉头紧锁", "心中一惊", "心中一凛",
    "一股暖流", "一股寒意", "空气仿佛凝固", "气氛顿时", "全场寂静",
    "鸦雀无声", "众人不禁", "所有人都", "不得不说", "值得一提的是",
    "总而言之", "综上所述", "由此可见", "毫无疑问", "毋庸置疑",
    "令人惊讶的是", "让人意想不到的是", "谁也没有想到", "万万没想到",
    "命运的齿轮", "新的篇章", "拉开序幕", "悄然改变", "悄无声息",
]
TRANSITION_WORDS = ["然而", "但是", "可是", "不过", "于是", "因此", "所以",
                    "随后", "接着", "然后", "之后", "此时", "这时", "突然",
                    "忽然", "猛地", "顿时", "立刻", "马上", "随即"]
CONFLICT_WORDS = ["拒绝", "威胁", "逼", "抢", "杀", "死", "打", "骂", "欠",
                  "债", "罚", "赶走", "开除", "退婚", "休", "夺", "偷",
                  "骗", "陷害", "质问", "怒", "恨", "怕", "逃", "追",
                  "查封", "停款", "扣", "赔", "输", "破产", "绝境", "危机"]
GOAL_WORDS = ["要", "必须", "一定要", "决定", "打算", "目标", "为了",
              "发誓", "答应", "承诺", "赚钱", "还清", "活下去", "报仇",
              "证明", "拿到", "找回", "救"]
SETTING_DUMP_WORDS = ["大陆", "境界", "等级", "分为", "体系", "宗门", "家族",
                      "势力", "规则", "传说", "据说", "相传", "历史",
                      "王朝", "帝国", "修炼", "灵气", "功法", "品阶"]
HOOK_END_WORDS = ["？", "……", "竟然", "居然", "没想到", "原来", "是谁",
                  "什么", "怎么会", "不好", "危险", "来了", "到了",
                  "完了", "等一下", "慢着", "住手"]

_SENT_SPLIT = re.compile(r"[。！？!?；;…]+")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _cjk_len(text: str) -> int:
    return len(_CJK.findall(text or ""))


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text or "") if len(s.strip()) >= 2]


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n|\n", text or "") if p.strip()]


def _cv(values: list[float]) -> float:
    """变异系数：越低越均匀（模板化信号）。"""
    if len(values) < 3:
        return 1.0
    mean = sum(values) / len(values)
    if mean <= 0:
        return 1.0
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(var) / mean


def analyze_ai_flavor(text: str) -> dict:
    """单篇/单章 AI 味检测。risk 0-100，越高越模板化。"""
    text = text or ""
    words = max(1, _cjk_len(text))
    sents = _sentences(text)
    paras = _paragraphs(text)
    cliche_hits = {w: text.count(w) for w in CLICHE_WORDS if text.count(w)}
    cliche_total = sum(cliche_hits.values())
    cliche_density = round(cliche_total * 1000 / words, 2)  # 每千字
    transition_total = sum(text.count(w) for w in TRANSITION_WORDS)
    transition_density = round(transition_total * 1000 / words, 2)
    # 句式重复：句首两字相同的句子占比
    heads = Counter(s[:2] for s in sents if len(s) >= 2)
    repeated_head = sum(c for c in heads.values() if c >= 3)
    sentence_repeat_ratio = round(repeated_head / max(1, len(sents)), 3)
    # 句长/段长均匀度
    sent_cv = round(_cv([len(s) for s in sents]), 3)
    para_cv = round(_cv([len(p) for p in paras]), 3)
    # 对话占比（引号内字数）
    dialogue_chars = sum(len(m) for m in re.findall(r"“[^”]*”", text))
    dialogue_ratio = round(dialogue_chars / words, 3)
    # 风险评分：各信号封顶叠加
    risk = 0.0
    risk += min(35, cliche_density * 7)          # 千字5个套话≈满
    risk += min(20, sentence_repeat_ratio * 60)  # 句首重复1/3≈满
    risk += 15 if sent_cv < 0.45 else 8 if sent_cv < 0.6 else 0
    risk += 10 if para_cv < 0.5 else 5 if para_cv < 0.7 else 0
    risk += min(10, max(0.0, transition_density - 6) * 2)
    risk += 10 if dialogue_ratio < 0.05 and words >= 1500 else \
        5 if dialogue_ratio < 0.1 and words >= 1500 else 0
    risk = round(min(100.0, risk), 1)
    level = "red" if risk >= 60 else "yellow" if risk >= 40 else "green"
    top_cliches = sorted(cliche_hits.items(), key=lambda x: -x[1])[:8]
    evidence = []
    if cliche_density >= 2:
        evidence.append(f"套话密度 {cliche_density}/千字（共{cliche_total}处），"
                        "高频：" + "、".join(f"{w}×{c}" for w, c in top_cliches[:5]))
    if sentence_repeat_ratio >= 0.2:
        evidence.append(f"句首重复率 {sentence_repeat_ratio:.0%}，句式单调")
    if sent_cv < 0.6:
        evidence.append(f"句长变异系数 {sent_cv}，句子长短过于均匀")
    if para_cv < 0.7:
        evidence.append(f"段落长度变异系数 {para_cv}，段落过于整齐")
    if transition_density > 8:
        evidence.append(f"转折/承接词密度 {transition_density}/千字，"
                        "然而/于是/随后类词过密")
    if dialogue_ratio < 0.1 and words >= 1500:
        evidence.append(f"对话占比仅 {dialogue_ratio:.0%}，叙述堆叠、人物不出声")
    return {"risk_score": risk, "level": level, "word_count": words,
            "cliche_density_per_1000": cliche_density,
            "cliche_total": cliche_total,
            "top_cliches": [{"word": w, "count": c} for w, c in top_cliches],
            "transition_density_per_1000": transition_density,
            "sentence_repeat_ratio": sentence_repeat_ratio,
            "sentence_length_cv": sent_cv, "paragraph_length_cv": para_cv,
            "dialogue_ratio": dialogue_ratio, "evidence": evidence}


def _skeleton(sentence: str) -> str:
    """句式骨架：去具体内容，留结构（长度桶+标点+首字类）。"""
    s = re.sub(r"[“”‘’]", "", sentence.strip())
    if not s:
        return ""
    bucket = "短" if len(s) <= 10 else "中" if len(s) <= 25 else "长"
    return f"{s[:2]}|{bucket}"


def structure_similarity(chapters: list[dict]) -> dict:
    """每章开头/结尾句式雷同检测。chapters: [{chapter_number, content}]"""
    openings, endings = [], []
    for c in chapters:
        sents = _sentences(c.get("content") or "")
        if not sents:
            continue
        openings.append((c.get("chapter_number"), _skeleton(sents[0]),
                         sents[0][:30]))
        endings.append((c.get("chapter_number"), _skeleton(sents[-1]),
                        sents[-1][:30]))
    def dup(rows):
        groups: dict[str, list] = {}
        for num, sk, sample in rows:
            if sk:
                groups.setdefault(sk, []).append((num, sample))
        return [{"pattern": sk, "chapters": [n for n, _ in v],
                 "sample": v[0][1]} for sk, v in groups.items() if len(v) >= 3]
    open_dup, end_dup = dup(openings), dup(endings)
    total = max(1, len(openings))
    dup_ratio = round((sum(len(g["chapters"]) for g in open_dup)
                       + sum(len(g["chapters"]) for g in end_dup))
                      / (2 * total), 3)
    return {"opening_duplicates": open_dup, "ending_duplicates": end_dup,
            "duplicate_ratio": dup_ratio,
            "evidence": ([f"章首句式雷同：{g['chapters']}章同为「{g['sample']}…」式"
                          for g in open_dup[:3]]
                         + [f"章末句式雷同：{g['chapters']}章同为「{g['sample']}…」式"
                            for g in end_dup[:3]])}


EVENT_TYPES = {
    "查账揭穿": ["账", "查", "揭穿", "证据", "对质"],
    "打脸反击": ["打脸", "反击", "后悔", "跪", "道歉"],
    "谈判博弈": ["谈判", "条件", "交易", "筹码", "让步"],
    "险胜脱困": ["逃", "追杀", "脱困", "险", "救"],
    "情感兑现": ["心动", "告白", "拥抱", "眼泪", "原谅"],
    "悬念揭露": ["真相", "原来", "秘密", "身份", "揭开"],
    "代价抉择": ["选择", "代价", "放弃", "牺牲", "抉择"],
    "日常经营": ["食堂", "采买", "供货", "经营", "生意"],
}


def structure_fingerprint(chapters: list[dict]) -> dict:
    """章结构指纹：每章主导事件类型，同构占比过高=每章一个骨架。"""
    rows = []
    for c in chapters:
        text = c.get("content") or ""
        if not text.strip():
            continue
        scores = {k: sum(text.count(w) for w in ws)
                  for k, ws in EVENT_TYPES.items()}
        dominant = max(scores, key=scores.get) if max(scores.values()) else "未分类"
        rows.append({"chapter_number": c.get("chapter_number"),
                     "dominant_event": dominant})
    counts = Counter(r["dominant_event"] for r in rows
                     if r["dominant_event"] != "未分类")
    total = max(1, len(rows))
    top_type, top_count = (counts.most_common(1) or [("无", 0)])[0]
    same_ratio = round(top_count / total, 3)
    # 连续同构最长串
    longest = run = 1
    for a, b in zip(rows, rows[1:]):
        run = run + 1 if a["dominant_event"] == b["dominant_event"] else 1
        longest = max(longest, run)
    return {"chapters": rows, "dominant_type": top_type,
            "same_structure_ratio": same_ratio,
            "longest_same_run": longest if rows else 0,
            "evidence": ([f"{top_count}/{len(rows)}章同为「{top_type}」骨架"
                          f"（占比{same_ratio:.0%}），最长连续{longest}章同构"]
                         if same_ratio >= 0.4 and len(rows) >= 5 else [])}


def opening_check(chapters: list[dict]) -> dict:
    """开篇专项：前3章钩子/主角目标/冲突密度/信息倾倒/章末钩子。"""
    first3 = sorted(chapters, key=lambda c: c.get("chapter_number") or 0)[:3]
    items, fixes = [], []
    if not first3:
        return {"score": 0, "level": "red", "items": [], "fixes":
                ["没有可检查的开篇章节，先生成前3章再预检"]}
    score = 100.0
    ch1 = first3[0].get("content") or ""
    head = ch1[:500]
    hook_signals = (head.count("？") + head.count("!")
                    + sum(head.count(w) for w in CONFLICT_WORDS)
                    + len(re.findall(r"\d", head)) // 3)
    hook_ok = hook_signals >= 3
    items.append({"key": "opening_hook", "label": "第1章开篇钩子",
                  "ok": hook_ok,
                  "evidence": f"前500字冲突/疑问信号 {hook_signals} 处"})
    if not hook_ok:
        score -= 25
        fixes.append("第1章前500字没有冲突或疑问：把主角的麻烦/损失/反常"
                     "提前到第一段，先出事再交代背景")
    goal_hits = sum(ch1.count(w) for w in GOAL_WORDS)
    goal_ok = goal_hits >= 5
    items.append({"key": "protagonist_goal", "label": "主角目标可见",
                  "ok": goal_ok, "evidence": f"第1章目标类信号 {goal_hits} 处"})
    if not goal_ok:
        score -= 15
        fixes.append("第1章看不出主角想要什么：给主角一个具体目标和期限"
                     "（还多少钱、几天内、拿不到会怎样）")
    dump_hits = sum(ch1[:1500].count(w) for w in SETTING_DUMP_WORDS)
    dump_ok = dump_hits <= 8
    items.append({"key": "info_dump", "label": "开篇信息倾倒",
                  "ok": dump_ok,
                  "evidence": f"第1章前1500字设定类词 {dump_hits} 处"})
    if not dump_ok:
        score -= 20
        fixes.append("开篇设定倾倒：删境界/势力/历史介绍，只留与本章冲突"
                     "直接相关的信息，其余用到时再给")
    for c in first3:
        text = c.get("content") or ""
        words = max(1, _cjk_len(text))
        conflict_density = round(
            sum(text.count(w) for w in CONFLICT_WORDS) * 1000 / words, 2)
        ok = conflict_density >= 3
        items.append({"key": f"conflict_ch{c.get('chapter_number')}",
                      "label": f"第{c.get('chapter_number')}章冲突密度",
                      "ok": ok,
                      "evidence": f"冲突信号 {conflict_density}/千字"})
        if not ok:
            score -= 10
            fixes.append(f"第{c.get('chapter_number')}章冲突密度低："
                         "每章至少一个有人反对主角、且有代价的事件")
        tail = text[-300:]
        end_hook = any(w in tail for w in HOOK_END_WORDS)
        items.append({"key": f"end_hook_ch{c.get('chapter_number')}",
                      "label": f"第{c.get('chapter_number')}章章末钩子",
                      "ok": end_hook,
                      "evidence": "章末有悬念信号" if end_hook
                      else "章末平收，无悬念"})
        if not end_hook:
            score -= 10
            fixes.append(f"第{c.get('chapter_number')}章结尾平收："
                         "章末留一个未解问题/新威胁/反转，不要总结收尾")
    score = round(max(0.0, score), 1)
    level = "green" if score >= 75 else "yellow" if score >= 50 else "red"
    return {"score": score, "level": level, "items": items, "fixes": fixes}


def signing_readiness(chapters: list[dict], *, duplicate_titles: int = 0,
                      plot_repeat_pairs: int = 0) -> dict:
    """签约就绪度：红黄绿 + 逐项证据 + 按优先级修改清单。

    chapters: [{chapter_number, content, title}]，只用有正文的章。
    不承诺过审：平台标准不公开，本报告是风险信号汇总。
    """
    usable = [c for c in chapters if (c.get("content") or "").strip()]
    fixes: list[dict] = []
    if not usable:
        return {"level": "red", "label": "未就绪", "score": 0,
                "advice": "没有可检查的正文，先生成章节再预检",
                "ai_flavor": None, "opening": None, "structure": None,
                "fixes": [], "disclaimer": _DISCLAIMER}
    full_text = "\n\n".join(c["content"] for c in usable)
    flavor = analyze_ai_flavor(full_text)
    per_chapter = [{"chapter_number": c.get("chapter_number"),
                    "risk_score": analyze_ai_flavor(c["content"])["risk_score"]}
                   for c in usable]
    worst = sorted(per_chapter, key=lambda x: -x["risk_score"])[:5]
    opening = opening_check(usable)
    structure = structure_similarity(usable)
    fingerprint = structure_fingerprint(usable)
    score = 100.0
    score -= flavor["risk_score"] * 0.45
    score -= (100 - opening["score"]) * 0.35
    score -= structure["duplicate_ratio"] * 40
    if fingerprint["same_structure_ratio"] >= 0.4:
        score -= (fingerprint["same_structure_ratio"] - 0.4) * 40
    score -= min(20, duplicate_titles * 10)
    score -= min(20, plot_repeat_pairs * 10)
    if len(usable) < 3:
        score -= 15
    score = round(max(0.0, min(100.0, score)), 1)
    if flavor["level"] == "red":
        fixes.append({"priority": 1, "kind": "ai_flavor",
                      "detail": "全书AI味/模板化风险高：" +
                      "；".join(flavor["evidence"][:3]),
                      "action": "先改最严重的章（" + "、".join(
                          f"第{w['chapter_number']}章风险{w['risk_score']}"
                          for w in worst[:3]) +
                      "）：删套话、句长拉开差距、对白口语化、加具体细节"})
    elif flavor["level"] == "yellow":
        fixes.append({"priority": 2, "kind": "ai_flavor",
                      "detail": "AI味中等：" + "；".join(flavor["evidence"][:2]),
                      "action": "投稿/签约前通读改一遍套话高频处"})
    for f in opening["fixes"]:
        fixes.append({"priority": 1 if opening["level"] == "red" else 2,
                      "kind": "opening", "detail": f,
                      "action": "开篇是平台编辑第一眼，先改前3章再申请"})
    if structure["duplicate_ratio"] >= 0.2:
        fixes.append({"priority": 2, "kind": "structure",
                      "detail": "；".join(structure["evidence"][:3]),
                      "action": "章首章末换句式：不要每章同一种开场/收尾"})
    if fingerprint["evidence"]:
        fixes.append({"priority": 2, "kind": "same_structure",
                      "detail": fingerprint["evidence"][0],
                      "action": "爽点与章结构轮换：谈判/误会/险胜/情感/悬念"
                                "交替，不要每章同一骨架；预检是下限不是公式"})
    if duplicate_titles:
        fixes.append({"priority": 1, "kind": "duplicate_title",
                      "detail": f"有 {duplicate_titles} 组重复标题",
                      "action": "先一键改名再申请，重复标题是明确质量问题"})
    if plot_repeat_pairs:
        fixes.append({"priority": 1, "kind": "plot_repeat",
                      "detail": f"有 {plot_repeat_pairs} 对情节高度重复",
                      "action": "改重复章的事件推进，不要换皮重演"})
    fixes.sort(key=lambda x: x["priority"])
    if score >= 75 and flavor["level"] != "red" and opening["level"] != "red":
        level, label = "green", "可尝试申请"
        advice = ("预检信号较好，可以申请；但平台标准不公开，"
                  "绿灯不保证过审")
    elif score >= 50:
        level, label = "yellow", "改完再申请"
        advice = ("有明显风险信号，建议按修改清单改完再申请，"
                  "别浪费签约机会")
    else:
        level, label = "red", "未就绪，别申请"
        advice = ("风险信号强，现在申请大概率被拒且浪费机会"
                  "（签约机会有限），先按清单整改")
    return {"level": level, "label": label, "score": score,
            "advice": advice, "chapter_count": len(usable),
            "ai_flavor": flavor, "worst_chapters": worst,
            "opening": opening, "structure": structure,
            "structure_fingerprint": fingerprint,
            "fixes": fixes, "disclaimer": _DISCLAIMER}


_DISCLAIMER = ("本预检为确定性文本信号检测（套话密度/句式重复/开篇钩子等），"
               "平台审核标准不公开、不给具体拒绝原因；预检结果只提示风险，"
               "不承诺过审。")
