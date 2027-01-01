"""平台签约/投稿前预检（确定性，不调用模型）。

背景：长篇签约申请、短故事发布均被平台以「不符合平台质量要求」拒绝。
平台不给具体原因，本模块只做可复现的文本信号检测：AI 味/模板化、
开篇钩子与冲突、结构雷同。结论是风险提示，不承诺过审——
预检绿灯不等于平台一定通过，红灯是明确信号先改再投，别浪费机会。
"""
import math
import re
from collections import Counter

# 签约规则隔离（第三轮复核）：长篇连载/半连载/完本/短故事各自
# 独立配置，互不套用门槛与检查项。来源为第三方转述（docs/08、
# docs/12，2026-12 查证），非官方原文，未核实项标「待确认」，
# 投稿/申请前以作家后台官方公告为准。
SIGNING_RULES = {
    "serial": {"label": "连载签约（长篇）", "kind": "long",
               "word_nodes": [20000, 50000, 80000],
               "word_threshold": 20000, "checks": ["water"],
               "completeness_check": False,
               "source_status": "第三方转述，待官方确认",
               "note": "2/5/8万节点各一次机会（转述）；Lv等级限制待确认"},
    "semi_serial": {"label": "半连载（满30万申请）", "kind": "long",
                    "word_nodes": [300000], "word_threshold": 300000,
                    "checks": ["water"], "completeness_check": False,
                    "source_status": "第三方转述，待官方确认",
                    "note": "先交付30万字，签约后继续连载（转述）"},
    "complete": {"label": "完本签约（按主分类15/30万）", "kind": "long",
                 "word_nodes": [150000, 300000],
                 "word_threshold": 300000,
                 "checks": ["completeness"],
                 "completeness_check": True,
                 "source_status": "第三方转述，待官方确认",
                 "note": "15万或30万档按主分类，创建页显示为准，待确认"},
    "short_story": {"label": "短故事投稿", "kind": "short",
                    "word_nodes": [6000], "word_threshold": 6000,
                    "tier_ranges": {"ultra_short": [8000, 24900],
                                    "mid_short": [25000, 80000]},
                    "checks": ["tier"], "completeness_check": False,
                    "source_status": "活动口径第三方转述，待官方确认",
                    "note": "6000字一般签约申请条件不保证签约；"
                            "8000-24900/25000-80000为千字万金第五期"
                            "活动档位非长期规则，保底需编辑评估，"
                            "档位按首次投稿字数定，全部待官方确认"},
}
LONG_SIGNING_MODES = ("serial", "semi_serial", "complete")


def signing_rule(mode: str) -> dict | None:
    """取独立签约规则；未知模式返回 None，不套用任何模式门槛。"""
    return SIGNING_RULES.get(mode or "")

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


# 多维骨架判定（2026-12-31 实证校准）：旧版单字关键词（账/查/救）
# 命中即定主导事件，会计题材全书必然「查账揭穿」83/83，润色改措辞
# 不改题材词，分数纹丝不动。新版只认多字短语、按冲突/推进/解决
# 三维 + 三段事件序列判定；题材相同但推进与解决不同，不算同构。
CONFLICT_TYPES = {
    "账目纠纷": ["账目不清", "对不上账", "亏空", "贪墨", "虚报", "克扣", "欠账", "赖账"],
    "权力压制": ["以势压人", "逼她就范", "逼他就范", "下令封", "仗势", "威胁开除", "逐出"],
    "人身威胁": ["追杀", "灭口", "绑架", "下毒", "暗算", "性命", "杀机"],
    "情感冲突": ["退婚", "误会她", "误会他", "冷战", "决裂", "吃醋", "心结"],
    "资源争夺": ["抢夺", "竞价", "争夺名额", "断供", "截胡", "垄断"],
    "身份秘密": ["真实身份", "身世之谜", "隐藏身份", "冒名", "替身"],
    "经营困境": ["入不敷出", "周转不灵", "货源断", "客源流失", "亏损", "倒闭"],
    "代价抉择": ["两难", "只能选一个", "不得不放弃", "以命换", "代价是"],
}
PROGRESSION_TYPES = {
    "调查取证": ["查账", "核对账目", "搜集证据", "走访", "暗中调查", "对质", "盘问", "验看"],
    "谈判交易": ["谈判", "讨价还价", "开出条件", "筹码", "让步", "签下契约", "达成交易"],
    "对抗冲突": ["当场翻脸", "动手", "交手", "围攻", "反击", "叫板", "对峙"],
    "逃亡脱困": ["逃出", "躲避追捕", "脱困", "突围", "藏身", "甩开追兵"],
    "日常经营": ["采买", "供货", "招呼客人", "盘点库存", "安排人手", "修缮", "备货"],
    "情感推进": ["敞开心扉", "互诉", "陪伴", "照顾她", "照顾他", "心意相通", "和好"],
    "揭秘反转": ["真相大白", "原来如此", "揭开秘密", "身份揭晓", "反转", "另有隐情"],
    "抉择行动": ["作出选择", "决定放弃", "咬牙答应", "孤注一掷", "铤而走险"],
}
RESOLUTION_TYPES = {
    "证据定局": ["证据确凿", "无可抵赖", "当场认罪", "水落石出", "铁证如山"],
    "妥协让步": ["各退一步", "达成和解", "赔礼道歉", "答应赔偿", "握手言和"],
    "险胜脱困": ["有惊无险", "化险为夷", "死里逃生", "险险避过"],
    "情感兑现": ["相拥而泣", "破涕为笑", "重归于好", "心结解开"],
    "收获落地": ["满载而归", "赚了一笔", "口碑传开", "生意红火", "拿到名额"],
    "代价兑现": ["付出代价", "自食其果", "损失惨重", "伤痕累累"],
    "悬念留白": ["未完待续", "另有打算", "拭目以待", "风雨欲来", "暗流涌动"],
    "打脸反击": ["颜面扫地", "灰溜溜", "自取其辱", "搬起石头", "哑口无言"],
}
# 兼容旧引用
EVENT_TYPES = PROGRESSION_TYPES


def _classify(text: str, table: dict) -> str:
    scores = {k: sum(text.count(w) for w in ws) for k, ws in table.items()}
    best = max(scores, key=scores.get) if scores else "未分类"
    return best if scores.get(best, 0) >= 1 else "未分类"


def _segments(text: str) -> list[str]:
    paras = _paragraphs(text)
    if len(paras) >= 3:
        n = len(paras)
        return ["\n".join(paras[:n // 3]), "\n".join(paras[n // 3:2 * n // 3]),
                "\n".join(paras[2 * n // 3:])]
    third = max(1, len(text) // 3)
    return [text[:third], text[third:2 * third], text[2 * third:]]


def chapter_skeleton(content: str) -> dict:
    """单章骨架：冲突类型 + 三段推进序列 + 解决方式。"""
    text = content or ""
    segs = _segments(text)
    progression = [_classify(seg, PROGRESSION_TYPES) for seg in segs]
    sequence: list[str] = []
    for step in progression:  # 压缩连续重复，只留事件推进顺序
        if step != "未分类" and (not sequence or sequence[-1] != step):
            sequence.append(step)
    conflict = _classify(text, CONFLICT_TYPES)
    resolution = _classify(segs[-1] if segs else text, RESOLUTION_TYPES)
    if resolution == "未分类":
        resolution = _classify(text, RESOLUTION_TYPES)
    skeleton = "→".join(sequence) if sequence else "未分类"
    return {"conflict_type": conflict, "progression": progression,
            "progression_sequence": sequence, "resolution_type": resolution,
            "skeleton": skeleton,
            "full_skeleton": f"{conflict}|{skeleton}|{resolution}"}


def structure_fingerprint(chapters: list[dict]) -> dict:
    """多维同构判定：完整骨架重复 + 相邻同构 + 三维集中度。

    校准口径：题材词相同（都在查账）但推进序列/解决方式不同，
    同构率保持低位；事件序列与解决方式都雷同才判同构。
    """
    rows = []
    for c in chapters:
        text = c.get("content") or ""
        if not text.strip():
            continue
        sk = chapter_skeleton(text)
        rows.append({"chapter_number": c.get("chapter_number"),
                     "dominant_event": sk["skeleton"], **sk})
    total = max(1, len(rows))
    classified = [r for r in rows if r["skeleton"] != "未分类"]
    skeleton_counts = Counter(r["full_skeleton"] for r in classified)
    top_skeleton, top_count = (skeleton_counts.most_common(1)
                               or [("未分类", 0)])[0]
    exact_ratio = top_count / total
    adjacent_same = (sum(1 for a, b in zip(rows, rows[1:])
                         if a["full_skeleton"] == b["full_skeleton"]
                         and a["skeleton"] != "未分类")
                     / max(1, len(rows) - 1)) if len(rows) > 1 else 0.0
    dim_tops: dict[str, dict] = {}
    concentration = []
    for key, label in (("conflict_type", "冲突"), ("skeleton", "推进序列"),
                       ("resolution_type", "解决方式")):
        counts = Counter(r[key] for r in rows if r[key] != "未分类")
        top, cnt = (counts.most_common(1) or [("未分类", 0)])[0]
        ratio = cnt / total
        dim_tops[label] = {"type": top, "count": cnt,
                           "ratio": round(ratio, 3)}
        concentration.append(max(0.0, ratio - 0.4) / 0.6)
    dim_concentration = sum(concentration) / len(concentration)
    same_ratio = round(0.55 * exact_ratio + 0.25 * adjacent_same
                       + 0.20 * dim_concentration, 3)
    longest = run = 1
    for a, b in zip(rows, rows[1:]):
        run = run + 1 if a["full_skeleton"] == b["full_skeleton"] else 1
        longest = max(longest, run)
    evidence = []
    if same_ratio >= 0.4 and len(rows) >= 5:
        evidence.append(
            f"完整骨架「{top_skeleton}」占 {top_count}/{len(rows)} 章"
            f"（{exact_ratio:.0%}），相邻同构 {adjacent_same:.0%}，"
            + "，".join(f"{k}集中于「{v['type']}」{v['ratio']:.0%}"
                        for k, v in dim_tops.items())
            + f"，最长连续 {longest} 章同构")
    return {"chapters": rows, "dominant_type": top_skeleton,
            "dominant_skeleton": top_skeleton,
            "same_structure_ratio": same_ratio,
            "exact_skeleton_ratio": round(exact_ratio, 3),
            "adjacent_same_ratio": round(adjacent_same, 3),
            "dimension_tops": dim_tops,
            "longest_same_run": longest if rows else 0,
            "evidence": evidence}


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



SYNOPSIS_MARKERS = ["随后他", "随后她", "接着他", "接着她", "于是他", "于是她",
                    "他决定", "她决定", "就这样", "几天后", "数日后", "转眼间",
                    "经过一番", "最终他", "最终她", "从此以后", "与此同时他",
                    "与此同时她", "然后他", "然后她", "之后他", "之后她"]
CLOSURE_WORDS = ["尘埃落定", "大结局", "全书完", "圆满收场", "落下帷幕",
                 "再也没有", "从此过上", "终于安定", "一切都结束了",
                 "新的生活", "归于平静"]
ANTAGONIST_FATE = ["认罪伏法", "被逐出", "身败名裂", "自食其果", "锒铛入狱",
                   "当场认罪", "灰溜溜离开", "得到应有的惩罚", "下场凄惨"]
FORESHADOW_RESOLVED = ["真相大白", "水落石出", "谜团解开", "前因后果",
                       "原来如此", "终于明白"]
FORESHADOW_OPEN = ["谜团未解", "不知所踪", "下落不明", "悬而未决",
                   "未完待续", "更大的阴谋", "幕后黑手仍"]


def synopsis_style_ratio(text: str) -> dict:
    """梗概式叙事占比：只说发生了什么、不展示场景的概括句占比。

    结构失常官方定义含「梗概式写文，复述剧情提纲」（知乎转述
    2026-05 低质治理公告，时效见 docs/12）。
    """
    sents = _sentences(text or "")
    if not sents:
        return {"ratio": 0, "hits": 0, "sentences": 0}
    hits = sum(1 for sent in sents
               if any(m in sent for m in SYNOPSIS_MARKERS))
    return {"ratio": round(hits / len(sents), 3), "hits": hits,
            "sentences": len(sents)}


def completeness_check(chapters: list[dict],
                       is_finished: bool | None = None) -> dict:
    """完结完整度：完本签约第一道完结审核看故事是否完整闭环。

    is_finished 未确认时只提示确认、不重扣；确认未完结则明确
    不适合完本签约；确认已完结则查主线收束/反派结局/伏笔回收信号。
    """
    usable = sorted([c for c in chapters if (c.get("content") or "").strip()],
                    key=lambda c: c.get("chapter_number") or 0)
    tail = "\n".join(c["content"] for c in usable[-3:])
    closure = sum(tail.count(w) for w in CLOSURE_WORDS)
    fate = sum(tail.count(w) for w in ANTAGONIST_FATE)
    resolved = sum(tail.count(w) for w in FORESHADOW_RESOLVED)
    open_ends = sum(tail.count(w) for w in FORESHADOW_OPEN)
    signals = {"closure": closure, "antagonist_fate": fate,
               "foreshadow_resolved": resolved, "open_ends": open_ends}
    if is_finished is None:
        return {"status": "unknown", "score": 60, "signals": signals,
                "evidence": "是否已完结未确认：完本签约第一道是完结审核，"
                            "请先确认本书是否已写完闭环再申请"}
    if not is_finished:
        return {"status": "unfinished", "score": 20, "signals": signals,
                "evidence": "本书未完结：完本签约须整本写完闭环，"
                            "未完结申请会在完结审核被退回"}
    score = 40 + min(25, closure * 8) + min(20, fate * 7) \
        + min(15, resolved * 5) - min(20, open_ends * 7)
    score = round(max(0.0, min(100.0, score)), 1)
    missing = []
    if not closure:
        missing.append("结尾无收束信号（尘埃落定/圆满/新生活等）")
    if not fate:
        missing.append("末三章无反派结局交代")
    if open_ends and not resolved:
        missing.append("伏笔未回收信号多于回收信号")
    return {"status": "finished", "score": score, "signals": signals,
            "evidence": ("；".join(missing) if missing else
                         "末三章有收束/反派结局/伏笔回收信号")}


def innovation_proxy(chapters: list[dict], fingerprint: dict) -> dict:
    """创新度代理指标（非平台判定）：骨架多样性+类型覆盖+开篇差异。

    质量评估看题材切入/开篇事件/人物设定创新性（知乎转述，
    docs/12）；本指标只测文本内部多样性，不测与市面作品的雷同。
    """
    rows = fingerprint.get("chapters") or []
    diversity = 1 - (fingerprint.get("same_structure_ratio") or 0)
    conflicts = {r["conflict_type"] for r in rows
                 if r["conflict_type"] != "未分类"}
    resolutions = {r["resolution_type"] for r in rows
                   if r["resolution_type"] != "未分类"}
    coverage = (len(conflicts) + len(resolutions)) / 16
    classified = [r for r in rows if r["skeleton"] != "未分类"]
    classified_ratio = len(classified) / max(1, len(rows))
    score = round(min(100.0, diversity * 65 + coverage * 35), 1)
    if classified_ratio < 0.5:
        # 识别不出来≠多样性高：未分类占多数时资料不足，封顶中等
        score = min(score, 45.0)
    return {"score": score, "conflict_types": sorted(conflicts),
            "resolution_types": sorted(resolutions),
            "evidence": f"骨架可分类章占比 {classified_ratio:.0%}，多样性 {diversity:.0%}，冲突类型 "
                        f"{len(conflicts)} 种、解决方式 {len(resolutions)} 种"
                        "（内部多样性代理，不测与市面作品雷同）"}



FILLER_WORDS = ["众所周知", "不得不说", "总而言之", "由此可见", "毫无疑问",
                "值得一提的是", "综上所述", "说起来", "话说回来", "其实吧"]


def water_check(chapters: list[dict], full_text: str) -> dict:
    """注水/空洞代理：重复句占比 + 填充词密度 + 章长过短占比。

    半连载无完结审核，质量评估看结构失常/空洞注水/创新度；
    本指标为确定性代理，不等于平台判定。
    """
    sents = _sentences(full_text or "")
    counts = Counter(sents)
    repeated = sum(c for c in counts.values() if c >= 3)
    repeat_ratio = round(repeated / max(1, len(sents)), 3)
    words = max(1, _cjk_len(full_text or ""))
    filler_density = round(
        sum((full_text or "").count(w) for w in FILLER_WORDS) * 1000 / words, 2)
    short = [c for c in chapters if _cjk_len(c.get("content") or "") < 1500]
    short_ratio = round(len(short) / max(1, len(chapters)), 3)
    risk = round(min(100.0, repeat_ratio * 120
                     + min(30, filler_density * 10)
                     + short_ratio * 30), 1)
    return {"risk_score": risk, "repeat_sentence_ratio": repeat_ratio,
            "filler_density_per_1000": filler_density,
            "short_chapter_ratio": short_ratio,
            "evidence": f"重复句占比 {repeat_ratio:.0%}、填充词 "
                        f"{filler_density}/千字、短章占比 {short_ratio:.0%}"}


ABSTRACT_WORDS = ["心中", "仿佛", "宛如", "似乎", "意味深长", "波澜",
                  "命运", "悄然", "不禁", "深吸一口气"]


def semantic_diagnosis(chapters: list[dict]) -> list[dict]:
    """语义诊断：分类 + 原文证据句 + 解释，不只给分数。

    确定性语义信号：梗概式推进（概括代替场景）、抽象抒情代替具体
    细节、对白缺席（人物不出声）、套话堆叠。每条带逐字原文证据，
    供润色定向修改与人工核对；不是平台官方判定。
    """
    out = []
    for c in chapters:
        text = c.get("content") or ""
        if not text.strip():
            continue
        sents = _sentences(text)
        findings = []
        syn = synopsis_style_ratio(text)
        if syn["ratio"] >= 0.25:
            ev = next((x for x in sents if any(
                w in x for w in ("随后他", "接着他", "随后她", "接着她",
                                 "于是他", "于是她", "他决定", "她决定"))),
                sents[0] if sents else "")
            findings.append({"category": "梗概式推进", "evidence": ev[:120],
                             "interpretation": f"概括句占比 {syn['ratio']:.0%}，"
                             "在说发生了什么而非展示场景"})
        flavor = analyze_ai_flavor(text)
        if flavor["cliche_density_per_1000"] >= 3:
            ev = next((x for x in sents if any(
                w in x for w in CLICHE_WORDS)), "")
            findings.append({"category": "套话堆叠", "evidence": ev[:120],
                             "interpretation": "套话密度 "
                             f"{flavor['cliche_density_per_1000']}/千字，"
                             "高频：" + "、".join(
                                 t["word"] for t in flavor["top_cliches"][:4])})
        if flavor["dialogue_ratio"] < 0.08 and flavor["word_count"] >= 1200:
            findings.append({"category": "对白缺席",
                             "evidence": (sents[0][:120] if sents else ""),
                             "interpretation": f"对话占比仅 "
                             f"{flavor['dialogue_ratio']:.0%}，人物不出声、"
                             "叙述堆叠"})
        abstract_hits = sum(text.count(w) for w in ABSTRACT_WORDS)
        if abstract_hits * 1000 / max(1, flavor["word_count"]) >= 4:
            ev = next((x for x in sents if any(
                w in x for w in ABSTRACT_WORDS)), "")
            findings.append({"category": "抽象抒情代替细节",
                             "evidence": ev[:120],
                             "interpretation": "抽象词密度高，缺可核对的"
                             "具体动作/数字/物件细节"})
        if findings:
            out.append({"chapter_number": c.get("chapter_number"),
                        "findings": findings})
    return out


def _quote(text: str, limit: int = 100) -> str:
    sents = _sentences(text or "")
    return (sents[0][:limit] if sents else (text or "")[:limit])


def _grade(score: float) -> str:
    return "较好" if score >= 70 else "中等" if score >= 45 else "偏弱"


def book_quality_diagnosis(chapters: list[dict], *,
                           signing_mode: str = "unknown",
                           is_finished: bool | None = None,
                           characters: list[str] | None = None) -> dict:
    """全书质量诊断 A–H：确定性文本风险指标（第四轮复核标注）。

    每项等级+涉及章节+原文证据+影响+建议，并区分自动可改/须人工。
    全部为确定性文本信号代理（关键词/占比/指纹），不是语义判定、
    不是平台官方评分、不等于签约质量；AI味≠签约质量；
    内部重复≠外部原创性——无外部样本时外部原创性标无法验证。
    """
    usable = sorted([c for c in chapters if (c.get("content") or "").strip()],
                    key=lambda c: c.get("chapter_number") or 0)
    if not usable:
        return {"items": [], "indicator_kind": "确定性文本风险指标",
                "external_originality": {
                    "status": "无法验证",
                    "note": "无正文且无外部样本，外部原创性无法验证"},
                "note": "没有可诊断的正文"}
    full = "\n\n".join(c["content"] for c in usable)
    fingerprint = structure_fingerprint(usable)
    innovation = innovation_proxy(usable, fingerprint)
    per = []
    for c in usable:
        text = c["content"]
        flavor = analyze_ai_flavor(text)
        per.append({"n": c.get("chapter_number"), "text": text,
                    "ai_risk": flavor["risk_score"],
                    "dialogue": flavor["dialogue_ratio"],
                    "synopsis": synopsis_style_ratio(text)["ratio"],
                    "conflict": sum(text.count(w) for w in CONFLICT_WORDS),
                    "goal": sum(text.count(w) for w in GOAL_WORDS)})
    items = []

    # 每维数据来源/方法/局限/需模型/需人工（第三轮复核）：
    # 信号代理不冒充语义判定，数据不足显「无法充分判断」。
    _meta = {
        "A_innovation": ("全书正文骨架指纹+开篇原文", "冲突/解决类型多样性代理",
                         "不测与市面作品雷同，卖点语义无法由信号判定",
                         True, True),
        "B_characters": ("全书正文对话占比+人物名单出场计数",
                         "对话占比与出场分布代理",
                         "无人物名单/关系数据时弧光无法判断，同腔需语义复审",
                         True, True),
        "C_mainline": ("全书正文目标信号词+推进序列分布", "目标信号覆盖率代理",
                       "目标词出现≠主线成立，阶段目标须人工确认", True, True),
        "D_repeated_events": ("全书完整骨架指纹重复组", "内部骨架同构率",
                              "内部重复≠外部原创性，事件语义雷同需模型/人工",
                              True, True),
        "E_synopsis": ("全书概括句标记占比+最重章原文", "梗概式句式信号",
                       "句式信号≠场景质量，展示是否成立需语义复审", True, False),
        "F_chapter_value": ("逐章冲突/目标信号计数", "弱信号章占比代理",
                            "信号弱≠无价值，情感/铺垫章可能误判", True, True),
        "G_closure": ("末三章收束/反派结局/伏笔信号+完结确认",
                      "收束信号计数", "信号词≠真闭环；半连载不查整本闭环",
                      True, True),
        "H_logic": ("伏笔/时间跳跃信号词计数", "确定性代理（低置信）",
                    "查不出人物状态/数字/时间线真矛盾", True, True),
    }

    def add(key, label, grade, chapters_, evidence, impact, suggestion,
            auto, manual, sufficient=True):
        source, method, limitation, need_model, need_human = _meta[key]
        if not sufficient:
            grade = "无法充分判断"
        items.append({"key": key, "label": label, "grade": grade,
                      "chapters": chapters_, "evidence_chapters": chapters_,
                      "evidence": evidence, "impact": impact,
                      "suggestion": suggestion, "auto_fixable": auto,
                      "manual_needed": manual, "data_source": source,
                      "method": method, "limitations": limitation,
                      "needs_model": need_model, "needs_human": need_human,
                      "sufficient": sufficient,
                      "indicator_kind": "确定性文本风险指标",
                      "sufficiency": "可判断（信号代理）" if sufficient
                      else "无法充分判断"})

    # A 创新卖点：内部多样性代理；与市面作品雷同无法验证
    add("A_innovation", "A 创新卖点", _grade(innovation["score"]),
        [p["n"] for p in per[:3]],
        innovation["evidence"] + "；开篇原文：「" + _quote(per[0]["text"]) + "」",
        "卖点不清时编辑与读者第一眼抓不住这本书与同类书的区别",
        "用一句话说清独特设定/人物处境/爽点机制并在开篇与简介兑现；"
        "内部多样性低先换冲突与解决方式组合",
        "冲突/解决方式可选建议可自动给出", "卖点定位与题材切入须人工定版",
        sufficient=len(per) >= 3)
    # B 人物：对话占比 + 人物出场分布
    names = [n for n in (characters or []) if n]
    name_counts = {n: full.count(n) for n in names}
    low_dialogue = [p["n"] for p in per if p["dialogue"] < 0.08]
    avg_dialogue = sum(p["dialogue"] for p in per) / len(per)
    b_score = min(100, avg_dialogue * 400) - min(
        30, len(low_dialogue) / len(per) * 30)
    add("B_characters", "B 人物", _grade(b_score), low_dialogue[:10],
        f"全书平均对话占比 {avg_dialogue:.0%}，对白缺席章 "
        f"{len(low_dialogue)}/{len(per)}"
        + (f"；人物出场 {name_counts}" if names else "；未提供人物名单，"
           "人物弧光无法验证")
        + "；证据：「" + _quote(
            next((p["text"] for p in per if p["n"] in low_dialogue),
                 per[0]["text"])) + "」",
        "人物不出声、说话同腔会显得空洞，人物弧光撑不起长篇追读",
        "给主要人物可辨认的说话方式与欲望/代价，叙述堆叠章改对白交锋",
        "对白缺席章可定向润色", "人物弧光与关系变化须人工设计",
        sufficient=bool(names))
    # C 主线：目标信号与推进序列覆盖
    goal_chapters = [p["n"] for p in per if p["goal"] >= 3]
    c_score = len(goal_chapters) / len(per) * 100
    add("C_mainline", "C 主线", _grade(c_score),
        [p["n"] for p in per if p["goal"] < 3][:10],
        f"有明确目标信号的章 {len(goal_chapters)}/{len(per)}；"
        f"推进序列分布 {fingerprint['dimension_tops']}",
        "主线目标长期不可见会读成流水账，签约评估看主线是否清晰",
        "每阶段给主角可核对的目标与期限，章末推进或兑现一格",
        "目标信号弱章可提示补目标", "阶段主线与终局目标须人工确认",
        sufficient=len(per) >= 3)
    # D 重复事件：完整骨架重复组（内部重复，非外部原创性）
    rows = fingerprint["chapters"]
    groups: dict[str, list] = {}
    for r in rows:
        if r["skeleton"] != "未分类":
            groups.setdefault(r["full_skeleton"], []).append(
                r["chapter_number"])
    repeat_groups = sorted((v for v in groups.values() if len(v) >= 3),
                           key=len, reverse=True)
    d_score = 100 - fingerprint["same_structure_ratio"] * 100
    add("D_repeated_events", "D 重复事件（内部）", _grade(d_score),
        (repeat_groups[0] if repeat_groups else [])[:15],
        f"内部同构率 {fingerprint['same_structure_ratio']:.0%}，"
        f"重复骨架组 {len(repeat_groups)} 组"
        + (f"，最大组 {repeat_groups[0]}" if repeat_groups else "")
        + "；此为内部重复，不等于与外部作品雷同",
        "事件换皮重演是结构失常/注水的直接信号",
        "重复组内换冲突推进与解决方式，或合并删减无独立价值的章",
        "骨架可选建议与定向重写可自动", "删章/并章须人工拍板")
    # E 梗概式
    syn = synopsis_style_ratio(full)
    worst_syn = sorted(per, key=lambda p: -p["synopsis"])[:5]
    add("E_synopsis", "E 梗概式叙事",
        _grade(100 - syn["ratio"] * 250),
        [p["n"] for p in worst_syn if p["synopsis"] >= 0.25],
        f"全书梗概式概括句占比 {syn['ratio']:.0%}"
        f"（{syn['hits']}/{syn['sentences']}句），最重章 "
        + "、".join(f"第{p['n']}章{p['synopsis']:.0%}" for p in worst_syn)
        + "；证据：「" + _quote(worst_syn[0]["text"]) + "」",
        "梗概式写文是结构失常官方定义之一，只说发生什么不展示场景",
        "概括句改场景：对白、动作、可核对细节，删流水账推进词",
        "梗概最重章可定向润色", "大面积梗概须人工判断删改范围")
    # F 章节独立价值：无冲突/无目标/无兑现信号的章
    weak = [p for p in per if p["conflict"] < 3 and p["goal"] < 3]
    add("F_chapter_value", "F 章节独立价值",
        _grade(100 - len(weak) / len(per) * 120),
        [p["n"] for p in weak][:15],
        f"冲突与目标信号都弱的章 {len(weak)}/{len(per)}"
        + ("；证据：第" + str(weak[0]["n"]) + "章「"
           + _quote(weak[0]["text"]) + "」" if weak else ""),
        "无独立价值的章拖节奏、显注水，拉低整本质量评估",
        "弱章补有代价的冲突或爽点兑现，无推进价值的考虑合并",
        "弱章清单与补冲突提示可自动", "合并/删除章节须人工")
    # G 结构收束
    completeness = completeness_check(usable, is_finished)
    if signing_mode == "semi_serial":
        g_grade, g_ev = "中等", ("半连载无完结审核，不查整本闭环；"
                                 "仍看阶段收束与追读钩子。末章证据：「"
                                 + _quote(per[-1]["text"]) + "」")
    else:
        g_grade, g_ev = _grade(completeness["score"]), completeness["evidence"]
    add("G_closure", "G 结构收束", g_grade,
        [p["n"] for p in per[-3:]], g_ev,
        "完本模式先过完结审核；半连载阶段不收束会影响追读与推荐评估",
        "阶段目标兑现、反派阶段性结局、伏笔回收在阶段末交代",
        "收束信号缺失可提示", "结局与伏笔回收设计须人工",
        sufficient=(signing_mode == "complete"
                    and is_finished is not None))
    # H 逻辑漏洞：确定性代理（时间/数字/伏笔未回收信号），低置信
    open_ends = sum(full.count(w) for w in FORESHADOW_OPEN)
    resolved = sum(full.count(w) for w in FORESHADOW_RESOLVED)
    time_jumps = sum(full.count(w) for w in
                     ("几天后", "数日后", "转眼间", "多年后", "翌日"))
    h_score = 80 - min(30, open_ends * 6) - min(20, time_jumps)
    add("H_logic", "H 逻辑漏洞（代理，低置信）", _grade(h_score),
        [p["n"] for p in per[-3:]],
        f"伏笔未回收信号 {open_ends} 处、回收信号 {resolved} 处、"
        f"时间跳跃词 {time_jumps} 处；确定性代理查不出人物状态/"
        "数字/时间线真矛盾，须复审与人工通读",
        "逻辑混乱是质量评估明确扣分项，代理信号只能提示复查范围",
        "对时间跳跃与未回收伏笔逐处核对时间线、人物状态、数字口径",
        "信号定位可自动", "真逻辑判定须人工/模型复审",
        sufficient=False)
    # 独立副本诊断样本选取（供真实作品副本逐类核对）
    turning = []
    for a, b in zip(rows, rows[1:]):
        if a["full_skeleton"] != b["full_skeleton"]:
            turning.append(b["chapter_number"])
    samples = {
        "first3": [p["n"] for p in per[:3]],
        "repeat_group": (repeat_groups[0] if repeat_groups else []),
        "ai_flavor_worst": [p["n"] for p in
                            sorted(per, key=lambda x: -x["ai_risk"])[:5]],
        "synopsis_worst": [p["n"] for p in worst_syn],
        "turning_points": turning[:10],
        "ending": [p["n"] for p in per[-3:]],
    }
    return {"items": items, "samples": samples,
            "indicator_kind": "确定性文本风险指标",
            "indicator_note": "A–H 均为确定性文本风险指标（信号代理），"
                              "非语义判定、非官方评分、不等于签约质量；"
                              "等级只提示复查范围",
            "external_originality": {
                "status": "无法验证",
                "note": "内部重复检测不等于外部原创性；无外部已签约/"
                        "在架作品原文样本对照时，外部原创性无法验证，"
                        "不得用内部绿灯冒充原创性通过"},
            "ai_flavor_note": "AI味是文本风险信号，不等于签约质量；"
                              "签约质量还看创新、人物、主线、逻辑与收束",
            "reference_only": True}


def _opening_metrics(text: str) -> dict:
    flavor = analyze_ai_flavor(text)
    first1000 = (text or "")[:1000]
    return {"ai_risk": flavor["risk_score"],
            "cliche_density": flavor["cliche_density_per_1000"],
            "dialogue_ratio": flavor["dialogue_ratio"],
            "conflict_hits_first1000": sum(
                first1000.count(w) for w in CONFLICT_WORDS)}


def opening_benchmark(chapters: list[dict],
                      samples: list[dict] | None = None) -> dict:
    """签约前同题材已签约/在架书开篇对照基准。

    samples 带开篇原文时算文本指标中位数对照；只有榜单元数据时
    如实标注无原文、不编造文本基准。基准只当参考，未与真实拒签对标。
    """
    usable = sorted([c for c in chapters if (c.get("content") or "").strip()],
                    key=lambda c: c.get("chapter_number") or 0)
    ours_text = "\n".join(c["content"] for c in usable[:3])
    ours = _opening_metrics(ours_text) if ours_text else None
    samples = samples or []
    with_text = [x for x in samples
                 if (x.get("opening_text") or x.get("content") or "").strip()]
    result = {"ours_first3": ours, "sample_count": len(samples),
              "sample_with_opening_text": len(with_text),
              "sample_titles": [x.get("title") for x in samples[:10]],
              "reference_only": True, "benchmark": None, "gaps": []}
    if not with_text:
        result["note"] = ("同题材样本只有榜单元数据、无开篇原文，"
                          "不编造文本基准；导入已签约书开篇样本后可对照")
        return result
    metrics = [_opening_metrics(x.get("opening_text") or x["content"])
               for x in with_text]
    benchmark = {}
    for key in metrics[0]:
        vals = sorted(m[key] for m in metrics)
        benchmark[key] = vals[len(vals) // 2]
    result["benchmark"] = benchmark
    if ours:
        if ours["ai_risk"] > benchmark["ai_risk"] + 10:
            result["gaps"].append(
                f"开篇AI味风险 {ours['ai_risk']} 高于基准 {benchmark['ai_risk']}")
        if ours["dialogue_ratio"] < benchmark["dialogue_ratio"] - 0.05:
            result["gaps"].append(
                f"开篇对话占比 {ours['dialogue_ratio']:.0%} 低于基准 "
                f"{benchmark['dialogue_ratio']:.0%}")
        if ours["conflict_hits_first1000"] < benchmark[
                "conflict_hits_first1000"]:
            result["gaps"].append("开篇前1000字冲突信号弱于基准")
    result["note"] = "基准为同题材已签约/在架样本开篇指标中位数，只当参考"
    return result


def signing_readiness(chapters: list[dict], *, duplicate_titles: int = 0,
                      plot_repeat_pairs: int = 0,
                      is_finished: bool | None = None,
                      signing_mode: str = "unknown") -> dict:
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
                "fixes": [], "disclaimer": _DISCLAIMER,
                "score_kind": SCORE_KIND, "reference_only": True,
                "semantic_diagnosis": []}
    full_text = "\n\n".join(c["content"] for c in usable)
    flavor = analyze_ai_flavor(full_text)
    per_chapter = [{"chapter_id": c.get("_id"),
                    "chapter_number": c.get("chapter_number"),
                    "title": c.get("title") or "",
                    "risk_score": analyze_ai_flavor(c["content"])["risk_score"]}
                   for c in usable]
    worst = sorted(per_chapter, key=lambda x: -x["risk_score"])[:5]
    opening = opening_check(usable)
    structure = structure_similarity(usable)
    fingerprint = structure_fingerprint(usable)
    completeness = completeness_check(usable, is_finished)
    water = water_check(usable, full_text)
    # 规则隔离：按模式独立配置取检查项；未知/短故事模式不套长篇
    # 完结或注水扣分，标待确认（短故事走 short_story 独立档位）。
    rule = signing_rule(signing_mode)
    mode_checks = (rule or {}).get("checks") or []
    check_water = "water" in mode_checks
    check_completeness = "completeness" in mode_checks
    innovation = innovation_proxy(usable, fingerprint)
    synopsis = synopsis_style_ratio(full_text)
    # 逐项扣分可解释：每项上限合计100，分数变化能对到具体项。
    # 权重校准：结构骨架25（平台拒因最相关）、AI味30、开篇25、
    # 章首章末雷同15、硬伤（重复标题/情节）5（硬伤另有预检拦截）。
    skeleton_ratio = fingerprint["same_structure_ratio"]
    breakdown = [
        {"key": "ai_flavor", "label": "AI味/模板化", "max_deduct": 20,
         "deduct": round(flavor["risk_score"] * 0.20, 1),
         "evidence": f"AI味风险 {flavor['risk_score']} 分"},
        {"key": "opening", "label": "开篇专项", "max_deduct": 20,
         "deduct": round((100 - opening["score"]) * 0.20, 1),
         "evidence": f"开篇专项 {opening['score']} 分"},
        {"key": "skeleton", "label": "结构骨架同构", "max_deduct": 20,
         "deduct": round(max(0.0, skeleton_ratio - 0.25) / 0.75 * 20, 1),
         "evidence": (f"同构率 {skeleton_ratio:.0%}（完整骨架重复 "
                      f"{fingerprint['exact_skeleton_ratio']:.0%}、相邻同构 "
                      f"{fingerprint['adjacent_same_ratio']:.0%}）")},
        {"key": "opening_ending_dup", "label": "章首章末雷同",
         "max_deduct": 10,
         "deduct": round(structure["duplicate_ratio"] * 10, 1),
         "evidence": f"章首章末雷同率 {structure['duplicate_ratio']:.0%}"},
        ({"key": "water", "label": "注水/空洞（半连载质量评估）",
          "max_deduct": 15,
          "deduct": round(water["risk_score"] * 0.15, 1),
          "evidence": water["evidence"]} if check_water else
         {"key": "completeness", "label": "完结完整度", "max_deduct": 15,
          "deduct": round((100 - completeness["score"]) * 0.15, 1),
          "evidence": completeness["evidence"]} if check_completeness else
         {"key": "signing_mode_unknown", "label": "签约模式待确认",
          "max_deduct": 15, "deduct": 0,
          "evidence": "签约模式未选/未知或为短故事，不套用长篇完结/"
                      "注水门槛，规则待官方确认"}),
        {"key": "innovation", "label": "创新度（内部多样性代理）",
         "max_deduct": 10,
         "deduct": round((100 - innovation["score"]) * 0.10, 1),
         "evidence": innovation["evidence"]},
        {"key": "synopsis_style", "label": "梗概式叙事", "max_deduct": 5,
         "deduct": round(max(0.0, synopsis["ratio"] - 0.15) / 0.85 * 5, 1),
         "evidence": f"梗概式概括句占比 {synopsis['ratio']:.0%}"
                     f"（{synopsis['hits']}/{synopsis['sentences']}句）"},
        {"key": "hard_defects", "label": "重复标题/情节重复",
         "max_deduct": 5,
         "deduct": round(min(5, duplicate_titles * 2.5
                             + plot_repeat_pairs * 2.5), 1),
         "evidence": f"重复标题 {duplicate_titles} 组、情节重复 "
                     f"{plot_repeat_pairs} 对"},
    ]
    if len(usable) < 3:
        breakdown.append({"key": "too_few", "label": "章节太少",
                          "max_deduct": 15, "deduct": 15,
                          "evidence": f"只有 {len(usable)} 章可检查"})
    score = round(max(0.0, min(100.0,
                               100 - sum(b["deduct"] for b in breakdown))), 1)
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
                      "action": "开篇信号供参考：切入方式任选（冲突/对白/悬念/处境），不强制统一结构；三章整体无抓手再改"})
    if structure["duplicate_ratio"] >= 0.2:
        fixes.append({"priority": 2, "kind": "structure",
                      "detail": "；".join(structure["evidence"][:3]),
                      "action": "章首章末换句式：不要每章同一种开场/收尾"})
    if fingerprint["evidence"]:
        fixes.append({"priority": 2, "kind": "same_structure",
                      "detail": fingerprint["evidence"][0],
                      "action": "按事件自然变化推进方式（谈判/误会/险胜/情感/悬念仅为可选参考，不强制轮换）"
                                "交替，不要每章同一骨架；预检是下限不是公式"})
    if check_water and water["risk_score"] >= 40:
        fixes.append({"priority": 2, "kind": "water",
                      "detail": "注水/空洞风险：" + water["evidence"],
                      "action": "删重复句与填充段，每章推进主线或兑现爽点，"
                                "短章合并或补冲突"})
    if check_completeness and (completeness["status"] != "finished"
                            or completeness["score"] < 60):
        fixes.append({"priority": 1, "kind": "completeness",
                      "detail": completeness["evidence"],
                      "action": "完本签约先过完结审核：确认已完结，主线收束、"
                                "反派结局、伏笔回收在末三章交代清楚"})
    if innovation["score"] < 45:
        fixes.append({"priority": 2, "kind": "innovation",
                      "detail": innovation["evidence"],
                      "action": "创新度代理偏低：换题材切入/开篇事件/人物设定，"
                                "冲突与解决方式别全书一种"})
    if synopsis["ratio"] >= 0.3:
        fixes.append({"priority": 2, "kind": "synopsis_style",
                      "detail": f"梗概式叙事占比 {synopsis['ratio']:.0%}，"
                                "只说发生了什么不展示场景",
                      "action": "概括句改场景：对白、动作、具体细节展示，"
                                "删随后他/接着他式流水账推进"})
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
        level, label = "green", "风险信号较低"
        advice = ("文本风险信号较低（非官方评分，未与真实拒签对标）；"
                  "平台标准不公开，绿灯不保证过审，是否申请由作者决定")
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
            "completeness": completeness, "water": water,
            "signing_mode": signing_mode, "signing_rule": rule,
            "innovation": innovation,
            "synopsis_style": synopsis,
            "fixes": fixes, "score_breakdown": breakdown,
            "score_kind": SCORE_KIND, "reference_only": True,
            "semantic_diagnosis": semantic_diagnosis(usable),
            "book_diagnosis": book_quality_diagnosis(
                usable, signing_mode=signing_mode,
                is_finished=is_finished),
            "disclaimer": _DISCLAIMER}



def compare_readiness(before: dict, after: dict) -> list[dict]:
    """分数变化逐项解释：哪项扣分变多/变少，各贡献多少分。"""
    b = {x["key"]: x for x in (before or {}).get("score_breakdown") or []}
    a = {x["key"]: x for x in (after or {}).get("score_breakdown") or []}
    rows = []
    for key in dict.fromkeys([*b, *a]):
        bd = (b.get(key) or {}).get("deduct", 0)
        ad = (a.get(key) or {}).get("deduct", 0)
        rows.append({"key": key,
                     "label": (a.get(key) or b.get(key) or {}).get("label", key),
                     "before_deduct": bd, "after_deduct": ad,
                     "score_delta": round(bd - ad, 1),
                     "evidence": (a.get(key) or {}).get("evidence", "")})
    rows.sort(key=lambda x: -abs(x["score_delta"]))
    return rows

SCORE_KIND = "文本风险指标（非官方评分）"
_DISCLAIMER = ("本分数是文本风险指标（非官方评分）：确定性文本信号检测"
               "（套话密度/句式重复/开篇钩子等），平台审核标准不公开、"
               "不给具体拒绝原因；预检结果只提示风险，不承诺过审。")
