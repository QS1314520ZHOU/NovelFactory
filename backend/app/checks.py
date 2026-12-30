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
    m = re.match(r"^([^\n。！？]{1,12})。([\"“「『])", first_para) or \
        re.match(r"^([班学工课门店厂校院会场馆]了)。", first_para)
    if m:
        frag = re.sub(r"[\s\"“”「」『』]", "", m.group(1))
        cjk = len(re.findall(r"[一-鿿]", frag))
        if 0 < cjk <= 3 and len(frag) <= 4:
            # 合法短开篇（完整谓词/状态句）不误报：完了。/夜深了。/天亮了。等
            complete_short = {
                "完了", "好了", "够了", "算了", "罢了", "来了", "走了", "醒了",
                "哭了", "笑了", "夜深了", "天亮了", "天黑了", "下班了", "上班了",
                "放学了", "开饭了", "下雨了", "起风了", "天冷了", "天热了",
                "没事了", "没人了", "到家了", "出发了", "结束了", "开始了",
            }
            # 残缺强信号：场所/机构名词+了 缺动词（班了/学了应为下班了/放学了）
            fragment = bool(re.match(r"^[班学工课门店厂校院会场馆]了$", frag)) \
                or cjk == 1
            if frag in complete_short:
                pass
            elif fragment:
                issues.append({"type": "内容完整性", "severity": "major",
                               "evidence": head, "location": "正文开头",
                               "suggestion": "首句过短且紧跟引号对话，疑似首句残缺/少字（如「班了。」应为「下班了。」），请核查并补全完整首句"})
            else:
                issues.append({"type": "内容完整性", "severity": "minor",
                               "evidence": head, "location": "正文开头",
                               "suggestion": "首句较短且紧跟引号对话，请核查是否为完整开篇（残缺少字需补全）"})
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


# 常见错别字/别字模式库（高置信、低误报；来源为常见错别字表与出版校对
# 常见别字清单）。只收几乎不可能合法出现的写法；可能作人名/专名的
# （如「方胜」可为人名）必须带上下文才命中。维护原则：宁缺毋滥，
# 新增词条须确认在正常小说文本中不会合法出现。
TYPO_WORDS: dict[str, str] = {
    "折成方胜": "折成方形", "叠成方胜": "叠成方形", "压成方胜": "压成方形",
    "方型": "方形", "再接再励": "再接再厉", "迫不急待": "迫不及待",
    "莫明其妙": "莫名其妙", "走头无路": "走投无路", "穿流不息": "川流不息",
    "名符其实": "名副其实", "原型毕露": "原形毕露",
    "饮鸠止渴": "饮鸩止渴", "一愁莫展": "一筹莫展", "变本加利": "变本加厉",
    "不可思义": "不可思议", "甘败下风": "甘拜下风", "自抱自弃": "自暴自弃",
    "一如继往": "一如既往", "震憾": "震撼",
    "侯车": "候车", "侯选": "候选", "既使": "即使", "既便": "即便",
    "做为": "作为", "座为": "作为", "以经": "已经",
    "必竟": "毕竟", "毕竞": "毕竟", "突如奇来": "突如其来",
    "无精打彩": "无精打采", "兴高彩烈": "兴高采烈", "神彩奕奕": "神采奕奕",
    "精典": "经典", "决对": "绝对", "绝队": "绝对",
    "克苦": "刻苦", "刻服": "克服",
    "留览": "浏览", "浏缆": "浏览", "锻练": "锻炼",
    "洁白无暇": "洁白无瑕", "渡假": "度假",
    "安祥": "安详", "爆燥": "暴躁", "烦燥": "烦躁", "急燥": "急躁",
    "松驰": "松弛", "一泄千里": "一泻千里",
    "气慨": "气概", "慷概": "慷慨", "愤概": "愤慨", "感概": "感慨",
    "脉博": "脉搏", "拼博": "拼搏", "博斗": "搏斗",
    "陷井": "陷阱", "针贬": "针砭", "辩别": "辨别",
    "帐本": "账本", "帐目": "账目", "记帐": "记账",
    "算帐": "算账", "结帐": "结账", "付帐": "付账",
    "迁徒": "迁徙", "九宵": "九霄", "云宵": "云霄",
    "严竣": "严峻", "修茸": "修葺", "萎糜": "萎靡",
    "坐阵": "坐镇", "沉缅": "沉湎", "蜇伏": "蛰伏",
    "决窍": "诀窍", "渲泄": "宣泄", "渲然": "哗然",
    "黄梁美梦": "黄粱美梦",
    "幅射": "辐射", "辐员": "幅员", "即然": "既然",
}

# 可能作专名/人名的别字：带作物/地理等上下文才自动修正，无上下文只提示不自动改
CONTEXT_TYPO_WORDS: dict[str, tuple[str, str]] = {
    # wrong: (right, 上下文关键词正则)
    "高梁": ("高粱", r"作物|粮食|地里|酒|穗|种植|收割|田|酿|杆|米|面|丰收|粮仓|收成|亩产"),
    "九洲": ("九州", r"天下|华夏|大地|统一|四海|八荒|神州|版图|山河"),
    "神洲": ("神州", r"天下|华夏|大地|四海|九州|版图|山河|故土"),
}

# 的/得/地明显误用（高置信模式）：
# - 动词+的+程度补语 应为 得（跑的快→跑得快）
# - 副词性叠词/状语+的+动词 应为 地（慢慢的走→慢慢地走）
_DE_PATTERNS = [
    (re.compile(r"(跑|走|说|写|看|听|笑|哭|长|来|去|做|打|跳|飞|游|唱|读|学|练|干|睡|吃|喝|跳|爬|站|坐|躺|站)的"
                r"(快|慢|好|多|少|远|近|高|低|大|小|早|晚|清楚|明白|漂亮|开心|认真|仔细|努力|勤奋|起劲|入神|出神)"),
     r"\1得\2"),
    (re.compile(r"(慢慢|轻轻|悄悄|默默|静静|缓缓|渐渐|深深|紧紧|牢牢|死死|苦苦|早早|匆匆|急急|忙忙|狠狠|重重|稳稳|悄悄然)的"
                r"(走|说|看|听|笑|哭|坐|站|躺|睡|吃|喝|写|读|想|等|望|盯|握|抱|拉|推|放|拿|转|回|进|出|来|去|开|关|停|动|摇|点头|摇头|叹|问|答)"),
     r"\1地\2"),
]
# 无意义重复字（非叠词、非对白口吃）：的的/是是/和和/也也/都都/就就/把把/被被/给给/从从
_REPEAT_WORDS = ["的的", "是是", "和和", "也也", "都都", "就就", "把把", "被被", "给给", "从从"]


def _typo_issue(original: str, replacement: str, text: str, idx: int) -> dict:
    start = max(0, idx - 15)
    return {"type": "错别字", "category": "typo", "severity": "minor",
            "evidence": text[start:idx + len(original) + 15],
            "location": "正文", "original": original, "replacement": replacement,
            "suggestion": f"「{original}」→「{replacement}」"}


def check_typos(text: str) -> list[dict]:
    """常见错别字/的得地误用/重复字确定性初筛（minor，喂校对修正/返工）。"""
    body = text or ""
    issues: list[dict] = []
    seen_spans: list[tuple[int, int]] = []

    def _add(original: str, replacement: str, idx: int) -> None:
        span = (idx, idx + len(original))
        if any(span[0] < e and s < span[1] for s, e in seen_spans):
            return
        seen_spans.append(span)
        issues.append(_typo_issue(original, replacement, body, idx))

    # 长词优先，避免短词抢占重叠区间
    for wrong, right in sorted(TYPO_WORDS.items(), key=lambda kv: -len(kv[0])):
        start = 0
        while True:
            idx = body.find(wrong, start)
            if idx < 0:
                break
            _add(wrong, right, idx)
            start = idx + len(wrong)
    # 专名类：有上下文才可自动改；无上下文只提示（auto_fix=False），防改坏人名/地名
    for wrong, (right, ctx_pat) in CONTEXT_TYPO_WORDS.items():
        start = 0
        while True:
            idx = body.find(wrong, start)
            if idx < 0:
                break
            window = body[max(0, idx - 12):idx + len(wrong) + 12]
            if re.search(ctx_pat, window):
                _add(wrong, right, idx)
            else:
                span = (idx, idx + len(wrong))
                if not any(span[0] < e and st < span[1] for st, e in seen_spans):
                    seen_spans.append(span)
                    it = _typo_issue(wrong, right, body, idx)
                    it["auto_fix"] = False
                    it["suggestion"] = (f"「{wrong}」可能是「{right}」的别字，也可能是专名，"
                                        "未自动修正，请人工核对")
                    issues.append(it)
            start = idx + len(wrong)
    for pi, (pat, repl) in enumerate(_DE_PATTERNS):
        for m in pat.finditer(body):
            if pi == 0:
                # 动词+的+程度词：后面紧跟「的+名词」时是定语/名词化结构
                # （如「跑的快的人」），不是得字误用，不报
                tail = body[m.end():m.end() + 4]
                if tail.startswith("的") or re.match(
                        r"^(人|事|物|话|样子|时候|地方|东西|声音|模样)", tail):
                    continue
            _add(m.group(0), pat.sub(repl, m.group(0), count=1), m.start())
    for w in _REPEAT_WORDS:
        start = 0
        while True:
            idx = body.find(w, start)
            if idx < 0:
                break
            # 三字以上连排（如对白「就就就」口吃）不报
            # AABB 叠词（和和气气/忙忙碌碌式）与固定搭配（把把关）不报
            aabb = (idx + 3 < len(body) and body[idx + 2] == body[idx + 3]
                    and body[idx + 2] != w[0])
            fixed = body[idx:idx + 3] in ("把把关",) or \
                body[max(0, idx - 1):idx + 2] in ("把把关",)
            if not aabb and not fixed and \
                    not (idx > 0 and body[idx - 1] == w[0]) and \
                    not (idx + 2 < len(body) and body[idx + 2] == w[0]):
                _add(w, w[0], idx)
            start = idx + 2
    issues.sort(key=lambda i: body.find(i["original"]))
    if len(issues) > 30:
        # 超出部分汇总提示，不静默丢弃（汇总项不可自动修正）
        extra = issues[30:]
        issues = issues[:30] + [{
            "type": "错别字汇总", "category": "typo_summary", "severity": "minor",
            "evidence": f"另有 {len(extra)} 处疑似错别字未逐条列出（如「{extra[0]['original']}」）",
            "location": "正文", "auto_fix": False,
            "suggestion": "错别字较多，请通篇校对后重新审查"}]
    return issues


def is_typo_issue(issue: dict) -> bool:
    return isinstance(issue, dict) and (
        issue.get("category") == "typo" or issue.get("type") == "错别字")


def parse_typo_fix(issue: dict) -> tuple[str, str] | None:
    """从 typo issue 解析可自动执行的替换（原文, 改后）；解析不了返回 None。

    优先结构化字段 original/replacement，其次 suggestion 的「原文→改后」。
    校验：原文/改后均 1-20 字、无换行、改后与原文长度差不过大（防模型
    借校对之名整句改写），不满足一律不自动改、留人工。
    """
    if not is_typo_issue(issue) or issue.get("auto_fix") is False:
        return None
    original = str(issue.get("original") or issue.get("wrong") or "").strip()
    replacement = str(issue.get("replacement") or issue.get("right") or "").strip()
    if not original or not replacement:
        m = re.search(r"「([^」]{1,20})」\s*(?:→|->|改为|应为)\s*「([^」]{1,20})」",
                      str(issue.get("suggestion") or ""))
        if m:
            original, replacement = m.group(1).strip(), m.group(2).strip()
    if not original or not replacement or original == replacement:
        return None
    if "\n" in original or "\n" in replacement or len(original) > 20 or len(replacement) > 20:
        return None
    if abs(len(replacement) - len(original)) > max(5, len(original) // 2):
        return None
    return original, replacement


def apply_typo_fixes(text: str, issues: list[dict]) -> tuple[str, list[dict], list[dict]]:
    """轻量校对修正：只替换能在正文唯一定位的 typo，其余留痕不改。

    返回 (新正文, 已修正记录, 未修正记录含原因)。不编造替换：
    解析失败/定位不到/出现多次（不唯一）一律不自动改。
    全部修正先在原文快照上定位、去重、查区间重叠，再从后往前一次性
    应用——替换产生的新文本不会被后续修正链式命中。
    """
    body = text or ""
    applied: list[dict] = []
    skipped: list[dict] = []
    planned: list[tuple[int, int, str, str, dict]] = []
    seen_fix: set[tuple[str, str]] = set()
    for issue in issues or []:
        if not is_typo_issue(issue):
            continue
        fix = parse_typo_fix(issue)
        if fix is None:
            skipped.append({"issue": issue, "reason": "改法无法解析，未自动修正，需人工校对"})
            continue
        original, replacement = fix
        if (original, replacement) in seen_fix:
            continue  # 同一修正重复上报只处理一次
        seen_fix.add((original, replacement))
        count = body.count(original)
        if count == 0:
            skipped.append({"original": original, "replacement": replacement,
                            "reason": "原文片段在正文中定位不到，未自动修正，需人工校对"})
        elif count > 1:
            skipped.append({"original": original, "replacement": replacement,
                            "reason": f"原文片段在正文中出现 {count} 次不唯一，未自动修正，需人工校对"})
        else:
            idx = body.find(original)
            if any(idx < e and st < idx + len(original)
                   for st, e, *_ in planned):
                skipped.append({"original": original, "replacement": replacement,
                                "reason": "与另一处自动修正区间重叠，未自动修正，需人工校对"})
                continue
            planned.append((idx, idx + len(original), original, replacement, issue))
    new_body = body
    for idx, end, original, replacement, issue in sorted(planned, reverse=True):
        new_body = new_body[:idx] + replacement + new_body[end:]
        applied.append({"original": original, "replacement": replacement,
                        "source": issue.get("source") or (
                            "deterministic" if issue.get("category") == "typo"
                            and issue.get("evidence") else "review")})
    applied.reverse()
    return new_body, applied, skipped


def quality_heuristics(text: str, *, word_count_min: int = 2000, word_count_max: int = 0,
                       word_count_tolerance_ratio: float = 1.15) -> dict:
    wc = count_cjk_words(text)
    dup_paras = duplicate_paragraphs(text)
    rep_sents = repeated_sentences(text)
    profile = language_profile(text)
    issues: list[dict] = check_opening_completeness(text) + check_typos(text)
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
        sim = max(containment(a, b), containment(b, a))
        if sim >= 0.5:
            issues.append({"type": "重复表达", "severity": "major",
                           "evidence": f"本章开头「{cur_p[0][:40]}」与上一章开头高度相似（{round(sim, 2)}）",
                           "location": "第1段", "suggestion": "更换开头方式与切入场景"})
    if len(cur_p) > 2 and len(prev_p) > 2:
        a = shingles(cur_p[-1], 6)
        b = shingles(prev_p[-1], 6)
        sim = max(containment(a, b), containment(b, a))
        if sim >= 0.5:
            issues.append({"type": "重复表达", "severity": "minor",
                           "evidence": f"本章结尾「{cur_p[-1][:40]}」与上一章结尾高度相似（{round(sim, 2)}）",
                           "location": "最后一段", "suggestion": "更换结尾钩子"})
    return issues


_MEMORY_CONTEXT = re.compile(
    r"回忆|想起|梦见|梦里|幻象|幻觉|遗像|墓碑|生前|当年|曾经|照片|相片|"
    r"信中|来信|遗书|录音|影像|画像|牌位|祭拜|扫墓|忌日|故人|亡者|死者|"
    r"倒叙|闪回|此前|那时|昔日|往事|旧事|多年前|几年前|去年|前年")
_ACTION_VERBS = ("说道|说|道|喊道|喊|问道|问|答道|答|笑道|笑|哭道|哭|"
                 "站起|站|走|跑|冲|抬手|点头|摇头|挥手|转身|坐下|坐|"
                 "开口|出声|应声|叹气|叹|看向|望向|伸手|推开|拿起")


def _direct_action_sentences(text: str, name: str) -> tuple[list[str], list[str]]:
    """找人物直接出场说话/行动的句子（紧邻主语），排除回忆语境。

    返回 (确定出场句, 疑似句)：仅被提及（他人对话里提到名字）不算出场；
    回忆/梦境/遗像等语境不算；「仿佛/似乎」等不确定表述归疑似。
    """
    sentences = [x.strip() for x in re.split(r"[。！？!?\n]+", text or "") if x.strip()]
    direct, ambiguous = [], []
    name_re = re.escape(name)
    patterns = [
        # 名字紧邻动作/说话动词（允许少量副词间隔）
        re.compile(rf"{name_re}(?:忽然|突然|慢慢|缓缓|轻轻|默默|静静|冷冷|淡淡|"
                   rf"低声|高声|大声|沉声|笑着|哭着)?(?:{_ACTION_VERBS})"),
        # 对白后署名： “……”名字说
        re.compile(rf"[”」』]\s*{name_re}(?:{_ACTION_VERBS})"),
    ]
    for i, sent in enumerate(sentences):
        if name not in sent:
            continue
        if not any(p.search(sent) for p in patterns):
            continue
        context = (sentences[i - 1] if i > 0 else "") + sent
        if _MEMORY_CONTEXT.search(context):
            continue
        if re.search(r"仿佛|似乎|好像|宛如|如同|错觉|看错", sent):
            ambiguous.append(sent)
        else:
            direct.append(sent)
    return direct, ambiguous


_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(s: str) -> int | None:
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    if not s or any(c not in _CN_NUM and c not in "十百" for c in s):
        return None
    total, section, number = 0, 0, 0
    for c in s:
        if c in _CN_NUM:
            number = _CN_NUM[c]
        elif c == "十":
            section += (number or 1) * 10
            number = 0
        elif c == "百":
            section += (number or 1) * 100
            number = 0
    return total + section + number


def detect_contradictions(text: str, ctx: dict) -> list[dict]:
    """针对人物当前状态、世界观规则做确定性矛盾筛查。"""
    issues: list[dict] = []
    characters = {c["name"]: c for c in ctx.get("characters", [])}
    # 1) 已死亡/昏迷/重伤/被囚禁的人物不应无解释地直接出场行动或说话。
    #    仅被提及、回忆/梦境/遗像语境不误报；疑似表述降 major。
    for name, c in characters.items():
        state = f"{c.get('condition', '')} {c.get('state_summary', '')}"
        direct, ambiguous = _direct_action_sentences(text, name)
        if re.search(r"死亡|已死|阵亡|身亡", state):
            if direct:
                issues.append({"type": "人物一致性", "severity": "critical",
                               "evidence": direct[0][:100],
                               "location": f"涉及人物「{name}」的段落",
                               "suggestion": f"{name} 当前状态为「{c.get('condition')}」，不应直接出场说话或行动；如为回忆/幻象需明确标注"})
            elif ambiguous:
                issues.append({"type": "人物一致性", "severity": "major",
                               "evidence": ambiguous[0][:100],
                               "location": f"涉及人物「{name}」的段落",
                               "suggestion": f"{name} 已死亡，正文以疑似/仿佛笔法写其行动，请明确标注为回忆/幻象或改写"})
        elif re.search(r"昏迷|重伤|瘫痪|被囚|关押|失踪", state):
            if direct and not re.search(r"醒|苏醒|挣脱|逃|被扶|搀|抬|背|抱|推着|轮椅", text):
                issues.append({"type": "人物一致性", "severity": "major",
                               "evidence": direct[0][:100],
                               "location": f"涉及人物「{name}」的段落",
                               "suggestion": f"{name} 当前状态为「{c.get('condition')}」，出场行动需交代原因或过渡"})
    # 2) 时间线冲突：正文明确写了早于已记录最新时间锚点的天数，且非倒叙语境。
    #    写了更晚的天数是时间推进、写同一天是正常，均不报。
    anchor_days = []
    for f in ctx.get("facts", []) or []:
        for m in re.finditer(r"第([一二三四五六七八九十百两\d]+)天", str(f)):
            d = _cn_to_int(m.group(1))
            if d is not None:
                anchor_days.append(d)
    if anchor_days:
        latest = max(anchor_days)
        for sent in re.split(r"[。！？!?\n]+", text or ""):
            for m in re.finditer(r"第([一二三四五六七八九十百两\d]+)天", sent):
                d = _cn_to_int(m.group(1))
                if d is not None and d < latest and not _MEMORY_CONTEXT.search(sent):
                    issues.append({"type": "时间线矛盾", "severity": "minor",
                                   "evidence": f"正文写「第{d}天」，而前文时间线已推进到「第{latest}天」",
                                   "location": "正文时间描述",
                                   "suggestion": "核对时间线，统一为最新时间锚点或补充倒叙说明"})
                    break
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
            if is_typo_issue(it) and it.get("original"):
                key = ("typo", it.get("original"), it.get("replacement"))
            else:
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


_RISK_MAP = {
    "无": "无", "none": "无", "no": "无", "低": "低", "low": "低",
    "中": "中", "medium": "中", "mid": "中", "高": "高", "high": "高",
    "未知": "未知", "unknown": "未知",
}


def normalize_risk(value) -> str:
    """风险等级归一化：英文/带空格/「高风险」等统一为 无|低|中|高|未知。"""
    v = str(value or "").strip().lower()
    v = v.removesuffix("风险").strip()
    return _RISK_MAP.get(v, "未知")


def normalize_bool(value) -> bool | None:
    """布尔归一化：字符串 "false"/"true"/是/否/0/1 等；无法判定返回 None。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    v = str(value or "").strip().lower()
    if v in ("true", "yes", "y", "1", "是", "通过", "合格"):
        return True
    if v in ("false", "no", "n", "0", "否", "不通过", "不合格"):
        return False
    return None
