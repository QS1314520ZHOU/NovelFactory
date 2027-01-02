"""确定性检查（不依赖模型）：字数、重复段落/句子、人物状态矛盾、时间线冲突、原创性相似度、合规词表。"""
from __future__ import annotations

import re

from . import platform_precheck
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


def _protected_spans(body: str, protected_terms) -> list[tuple[int, int]]:
    spans = []
    for term in protected_terms or []:
        t = str(term or "").strip()
        if len(t) < 2:
            continue
        start = 0
        while True:
            idx = body.find(t, start)
            if idx < 0:
                break
            spans.append((idx, idx + len(t)))
            start = idx + len(t)
    return spans


def check_typos(text: str, protected_terms=None) -> list[dict]:
    """常见错别字/的得地误用/重复字确定性初筛（minor，喂校对修正/返工）。

    protected_terms 为人物/地点/术语表：命中落在专名区间内不报，
    防把人名地名自创术语当错别字自动改坏。
    """
    body = text or ""
    protected = _protected_spans(body, protected_terms)
    issues: list[dict] = []
    seen_spans: list[tuple[int, int]] = []

    def _add(original: str, replacement: str, idx: int) -> None:
        span = (idx, idx + len(original))
        if any(span[0] < e and s < span[1] for s, e in protected):
            return  # 专名保护：不报、不自动改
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
            if any(idx < e and s < idx + len(wrong) for s, e in protected):
                start = idx + len(wrong)
                continue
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


_CONTINUITY_TYPES = {"时间线矛盾", "设定矛盾", "连续性矛盾", "前后矛盾",
                     "剧情重复", "与前章重复"}
_CONTINUITY_PATTERNS = (
    r"时间线(矛盾|冲突|倒流|不一致|错乱)", r"时间(倒流|矛盾|冲突)",
    r"时序(矛盾|冲突|倒置)", r"前后(矛盾|不一致|冲突)",
    r"与(前文|前章|上一章|上章)(矛盾|冲突|不一致|重复)",
    r"(剧情|情节|内容)与(前文|前章|上一章)重复", r"重复(剧情|情节|上一章|前章)",
    r"已死亡[^。；]{0,20}(出现|说话|行动|登场)", r"死人复活",
    r"(伤势|受伤|失踪|位置|能力|境界|年龄|身份|关系)(状态)?(不一致|矛盾|冲突|消失|恢复如初)",
    r"世界观(规则)?(违反|矛盾|冲突)", r"设定(矛盾|冲突|不一致)",
)


def is_continuity_issue(issue: dict) -> bool:
    """连续性硬伤识别：优先结构化 category/type，关键词只作兜底。

    铺垫不足、伏笔优化等普通 major 不命中；错别字永不算连续性问题。
    """
    if not isinstance(issue, dict) or is_typo_issue(issue):
        return False
    category = str(issue.get("category") or "").strip().lower()
    if category in ("continuity", "连续性", "timeline", "时间线"):
        return True
    if str(issue.get("type") or "").strip() in _CONTINUITY_TYPES:
        return True
    text = " ".join(str(issue.get(k) or "") for k in
                    ("type", "evidence", "suggestion", "location", "reason"))
    return any(re.search(p, text) for p in _CONTINUITY_PATTERNS)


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


def apply_typo_fixes(text: str, issues: list[dict],
                     protected_terms=None) -> tuple[str, list[dict], list[dict]]:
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
        # 专名保护：原文片段本身是/包含专名，或替换会改动专名，一律不自动改
        _terms = [str(t).strip() for t in (protected_terms or []) if len(str(t).strip()) >= 2]
        if any(t in original or original in t for t in _terms):
            skipped.append({"original": original, "replacement": replacement,
                            "reason": "涉及人物/地点/术语专名，未自动修正，需人工校对"})
            continue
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


# ============ 真实诊断 P0/P1 确定性门禁（2027-01-02） ============
# 能确定性判定的进 major 硬阻断（返工/发布预检）；只能提示语义风险的
# 记 minor + needs_semantic_review，标待语义复审，不假装已判定。
# 规则版本：门禁规则/扫描范围变更时递增，预检结果带此版本，
# 作者据此确认跑的是新规则而非旧结果（2027-01-03 全书扫描 v2：
# 不限状态全章扫描 + 人物被捕复活跨章接入 + 硬伤清单结构化）。
GATE_VERSION = "2027-01-03-v2"

def _gate_issue(kind, severity, evidence, location, suggestion, *,
                needs_semantic_review=False):
    issue = {"type": kind, "category": "deterministic_gate",
             "severity": severity, "evidence": str(evidence)[:140],
             "location": location, "suggestion": suggestion,
             "evidence_verified": True, "source": "deterministic"}
    if needs_semantic_review:
        issue["needs_semantic_review"] = True
        issue["review_status"] = "待语义复审"
    return issue


_EN_WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
_URL_OR_MAIL = re.compile(r"https?://\S+|www\.\S+|[\w.+-]+@[\w-]+\.[\w.]+",
                          re.I)


def check_foreign_language(text: str) -> list[dict]:
    """英文整句/大段英文混入中文正文（第41章英文整句开头实证）。

    英文专名/品牌/缩略词（CEO、KPI 等少量单词）不报；整句以英文为主
    （>=7 个英文词且汉字不多于英文词数）或整段大段英文判 major。
    带中文译注的整句降 minor 待复审（可能是有意的外语对白）。
    """
    body = _URL_OR_MAIL.sub(" ", text or "")
    if not body.strip():
        return []
    issues: list[dict] = []
    total_en = 0
    for para in split_paragraphs(body):
        words = _EN_WORD.findall(para)
        total_en += len(words)
        cjk = len(re.findall(r"[一-鿿]", para))
        if len(words) >= 35 and cjk * 2 < len(words):
            issues.append(_gate_issue(
                "英文混入", "major", para[:120], "正文段落",
                "整段以英文为主，疑似模型英文输出混入正文，须译成中文或删除"))
            continue
        for sent in re.split(r"(?<=[。！？.!?])\s*|\n+", para):
            sent = sent.strip()
            if not sent:
                continue
            sw = _EN_WORD.findall(sent)
            scjk = len(re.findall(r"[一-鿿]", sent))
            if len(sw) >= 7 and scjk <= len(sw):
                if re.search(r"译[：:]|中文意思|翻译过来", sent):
                    issues.append(_gate_issue(
                        "英文混入", "minor", sent[:120], "正文句子",
                        "英文整句带中文译注，请复审是否为有意的外语对白",
                        needs_semantic_review=True))
                else:
                    issues.append(_gate_issue(
                        "英文混入", "major", sent[:120], "正文句子",
                        "英文整句混入中文正文，须译成中文或删除，不得带英文原句发布"))
            if len(issues) >= 5:
                return issues
    if not issues and total_en >= 40:
        issues.append(_gate_issue(
            "英文混入", "minor", f"全章英文词约 {total_en} 个，密度偏高",
            "全章", "英文词密度偏高，请复审是否为专名/品牌堆叠或英文片段混入",
            needs_semantic_review=True))
    return issues[:5]


def check_title_repeated_in_body(text: str, title: str = "") -> list[dict]:
    """正文首行重复章节标题（发布包另加标题，正文再带一遍会双标题）。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return []
    title_norm = normalize_chapter_title(title or "")
    issues = []
    for ln in lines[:3]:
        clean = re.sub(r"^#{1,6}\s*", "", ln).strip(" 《》")
        if title_norm and len(title_norm) >= 3 and \
                normalize_chapter_title(clean) == title_norm:
            issues.append(_gate_issue(
                "首行重复标题", "major", ln[:80], "正文首行",
                "正文首行与章节标题重复，发布时会出现双标题，删除正文内的标题行"))
            break
    if not issues and len(lines) >= 2:
        a = normalize_chapter_title(re.sub(r"^#{1,6}\s*", "", lines[0]))
        b = normalize_chapter_title(re.sub(r"^#{1,6}\s*", "", lines[1]))
        if a and a == b and 4 <= len(a) <= 40:
            issues.append(_gate_issue(
                "首行重复标题", "major", lines[0][:80], "正文首行",
                "正文开头连续两行相同，疑似标题重复写入正文，删除一行"))
    return issues


_FINANCE_TITLE_TERMS = (
    "报销", "发票", "账本", "账目", "审计", "预算", "回款", "欠款", "贷款",
    "利息", "股权", "上市", "融资", "利润", "成本", "税务", "财务", "资金",
    "账户", "转账", "结算", "对账", "盘点", "库存", "采购", "供应商",
    "合同款", "货款", "定金", "尾款", "坏账", "流水", "凭证", "折旧",
    "应收", "应付", "现金流", "资产负债", "利润表", "杀猪盘", "理财",
    "股票", "基金", "债券", "抵押", "担保", "破产", "清算",
)


def check_title_finance_pileup(title: str) -> list[dict]:
    """标题金融/财务词扎堆：>=4 个不同财务词判 major，3 个待复审。

    会计题材标题带 1-2 个财务词正常；扎堆成词表式标题是模板化信号。
    """
    t = str(title or "")
    hits = [w for w in _FINANCE_TITLE_TERMS if w in t]
    # 长词包含短词时去重（如资产负债含负债类不重复计）
    hits = [w for w in hits
            if not any(w != o and w in o for o in hits)]
    if len(hits) >= 4:
        return [_gate_issue(
            "标题金融词扎堆", "major",
            f"标题《{t}》含 {len(hits)} 个财务词：{'、'.join(hits)}",
            "章节标题", "标题财务词扎堆成词表，改成写本章具体事件/冲突的标题")]
    if len(hits) == 3:
        return [_gate_issue(
            "标题金融词扎堆", "minor",
            f"标题《{t}》含 3 个财务词：{'、'.join(hits)}",
            "章节标题", "标题财务词偏多，请复审是否模板化",
            needs_semantic_review=True)]
    return []


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _parse_cn_amount(s: str) -> float | None:
    """中文金额解析：三千五百/三万五/一亿二千万/三点五万。"""
    s = (s or "").strip()
    if not s:
        return None
    if "点" in s:
        head, _, tail = s.partition("点")
        base = _parse_cn_amount(head)
        if base is None or not tail or \
                any(c not in _CN_DIGITS for c in tail):
            return None
        frac = sum(_CN_DIGITS[c] / (10 ** (i + 1))
                   for i, c in enumerate(tail))
        # 三点五万：head 不带大单位时整体乘尾随单位在外层处理不了，
        # 这里只处理纯小数部分已含单位的情形由调用方正则保证
        return base + frac
    total, section, number = 0.0, 0.0, 0.0
    seen = False
    for c in s:
        if c in _CN_DIGITS:
            number = _CN_DIGITS[c]
            seen = True
        elif c in _CN_UNITS:
            section += (number or 1) * _CN_UNITS[c]
            number = 0
            seen = True
        elif c == "万":
            section = (section + number) * 10000 if (section or number) \
                else 10000
            total += section
            section, number = 0.0, 0.0
            seen = True
        elif c == "亿":
            section = (section + number) * 100000000 if (section or number) \
                else 100000000
            total += section
            section, number = 0.0, 0.0
            seen = True
        else:
            return None
    return (total + section + number) if seen else None


_AMOUNT_LABELS = ("报销金额", "合同金额", "欠款", "赔偿金", "赔偿", "货款",
                  "定金", "尾款", "总价", "预算", "回款", "贷款", "利息",
                  "租金", "房租", "月薪", "工资", "售价", "进价", "罚款",
                  "奖金", "存款", "余额", "亏损", "利润", "成本", "报价",
                  "餐费", "车费", "费用", "金额", "款项", "债务", "投资")
_TINY_ITEMS = ("一碗面", "面条", "咖啡", "奶茶", "打车", "出租车", "公交",
               "地铁票", "早餐", "午饭", "晚饭", "盒饭", "一瓶水", "停车费",
               "一杯茶", "一碗饭", "包子", "馒头")
_MONTHLY_ITEMS = ("月薪", "工资", "房租", "租金", "生活费")


def _extract_amounts(text: str) -> list[dict]:
    body = text or ""
    rows: list[dict] = []
    spans: list[tuple[int, int]] = []

    def _sentence_bounds(start: int, end: int) -> tuple[int, int]:
        lo = max(body.rfind(c, 0, start) for c in "。！？\n；") + 1
        stops = [body.find(c, end) for c in "。！？\n；"]
        stops = [x for x in stops if x >= 0]
        return lo, (min(stops) + 1 if stops else len(body))

    def _label_at(idx: int) -> str:
        lo, hi = _sentence_bounds(idx, idx)
        window = body[max(lo, idx - 16):min(hi, idx + 24)]
        for lab in _AMOUNT_LABELS:
            if lab in window:
                return lab
        return ""

    def _add(value, start, end, raw):
        if value is None or value <= 0:
            return
        if any(start < e and s < end for s, e in spans):
            return
        spans.append((start, end))
        lo, hi = _sentence_bounds(start, end)
        rows.append({"value": float(value), "raw": raw,
                     "label": _label_at(start),
                     "context": body[max(lo, start - 30):min(hi, end + 30)],
                     "start": start})

    # 阿拉伯数字 + 单位
    for m in re.finditer(
            r"(\d+(?:\.\d+)?)\s*(万亿|亿|千万|百万|万|千)?\s*"
            r"(元|块钱|块|美元|人民币)", body):
        mult = {"万亿": 1e12, "亿": 1e8, "千万": 1e7, "百万": 1e6,
                "万": 1e4, "千": 1e3, None: 1}.get(m.group(2), 1)
        _add(float(m.group(1)) * mult, m.start(), m.end(), m.group(0))
    # 中文数字金额（含三点五万元：小数+大单位单独处理）
    for m in re.finditer(
            r"([零一二两三四五六七八九]+点[零一二两三四五六七八九]+)"
            r"(万亿|亿|万)\s*(元|块钱|块)", body):
        base = _parse_cn_amount(m.group(1))
        mult = {"万亿": 1e12, "亿": 1e8, "万": 1e4}[m.group(2)]
        _add(base * mult if base is not None else None,
             m.start(), m.end(), m.group(0))
    for m in re.finditer(
            r"([零一二两三四五六七八九十百千万亿]{1,14}?)\s*"
            r"(元|块钱|块)", body):
        raw_num = m.group(1)
        if len(raw_num) == 1 and raw_num in "十百千万亿":
            continue  # 「十元」类量词残片不单独判
        _add(_parse_cn_amount(raw_num), m.start(), m.end(), m.group(0))
    rows.sort(key=lambda r: r["start"])
    return rows


def check_amount_scale(text: str) -> list[dict]:
    """金额尺度异常：畸形单位/小额消费天价/同标签金额差百倍。

    畸形写法与天价小额消费是确定性硬伤 major；同标签金额不一致
    可能涉及不同对象/分期，标待语义复审（差百倍升 major 仍带复审标）。
    """
    body = text or ""
    issues: list[dict] = []
    for m in re.finditer(
            r"[零一二两三四五六七八九十百千万亿\d]+"
            r"(?:万万元|亿亿元|千千元|百百元|万万块|亿亿块)", body):
        issues.append(_gate_issue(
            "金额尺度异常", "major", m.group(0), "正文金额",
            "金额单位畸形（万万/亿亿叠加），核对正确金额尺度后改写"))
    amounts = _extract_amounts(body)
    for row in amounts:
        ctx = row["context"]
        if row["value"] >= 10000 and any(w in ctx for w in _TINY_ITEMS):
            issues.append(_gate_issue(
                "金额尺度异常", "major",
                f"「{row['raw']}」出现在小额消费语境：{ctx.strip()[:60]}",
                "正文金额", "小额消费金额尺度异常（疑似多写万/亿），核对后改写"))
        elif row["value"] >= 5000000 and \
                any(w in ctx for w in _MONTHLY_ITEMS):
            issues.append(_gate_issue(
                "金额尺度异常", "major",
                f"「{row['raw']}」出现在月薪/房租语境：{ctx.strip()[:60]}",
                "正文金额", "月薪/房租金额尺度异常（疑似多写万/亿），核对后改写"))
    # 括号内复述金额与正文金额不一致：三万元（3000元）
    for m in re.finditer(r"([^，。；\n]{2,30})[（(]([^）)]{2,20})[）)]", body):
        outer = _extract_amounts(m.group(1))
        inner = _extract_amounts(m.group(2))
        if outer and inner:
            a, b = outer[-1]["value"], inner[0]["value"]
            if a and b and max(a, b) / min(a, b) >= 10:
                issues.append(_gate_issue(
                    "金额尺度异常", "major", m.group(0)[:80], "正文金额",
                    "同一金额两种写法尺度不一致，核对正确金额后统一"))
    by_label: dict[str, list[dict]] = {}
    for row in amounts:
        if row["label"]:
            by_label.setdefault(row["label"], []).append(row)
    for label, rows in by_label.items():
        vals = sorted({r["value"] for r in rows if r["value"] >= 100})
        if len(vals) < 2:
            continue
        ratio = vals[-1] / vals[0]
        joined = " ".join(r["context"] for r in rows)
        if re.search(r"首付|尾款|定金|分期|预付|余款|订金|押金", joined):
            continue  # 分期/首尾款金额不同是正常结构
        if ratio >= 100:
            issues.append(_gate_issue(
                "金额尺度异常", "major",
                f"「{label}」同章出现 {vals[0]:g} 元与 {vals[-1]:g} 元，"
                f"相差 {ratio:.0f} 倍",
                "正文金额",
                "同标签金额尺度相差百倍，疑似万/亿写错；如为不同对象请在"
                "正文写清区分并复审确认",
                needs_semantic_review=True))
        elif ratio >= 10:
            issues.append(_gate_issue(
                "金额尺度异常", "minor",
                f"「{label}」同章出现 {vals[0]:g} 元与 {vals[-1]:g} 元，"
                f"相差 {ratio:.0f} 倍",
                "正文金额", "同标签金额不一致，请复审是否为同一笔款项",
                needs_semantic_review=True))
    return issues[:6]


def check_dialogue_overload(text: str) -> list[dict]:
    """对白过载：对白占比过高/连续对白段过长，叙述与动作缺席。"""
    body = (text or "").strip()
    wc = count_cjk_words(body)
    if wc < 1000:
        return []
    profile = language_profile(body)
    ratio = profile["dialogue_ratio"]
    paras = split_paragraphs(body)
    run = best = 0
    for p in paras:
        if p.lstrip().startswith(("“", "「", "『", '"')):
            run += 1
            best = max(best, run)
        else:
            run = 0
    if ratio >= 0.75 or (best >= 25 and ratio >= 0.5):
        return [_gate_issue(
            "对白过载", "major",
            f"对白占比约 {ratio:.0%}，最长连续对白 {best} 段",
            "全章", "对白过载、叙述与动作不足，补场景/动作/信息变化，"
                    "不要通篇聊天凑字")]
    if ratio >= 0.65:
        return [_gate_issue(
            "对白过载", "minor",
            f"对白占比约 {ratio:.0%}，最长连续对白 {best} 段",
            "全章", "对白占比偏高，请复审叙述与动作是否足够",
            needs_semantic_review=True)]
    return []


def chapter_gate_issues(text: str, title: str = "") -> list[dict]:
    """单章确定性门禁汇总（生产审查/发布预检/复检共用同一口径）。"""
    return (check_foreign_language(text)
            + check_title_repeated_in_body(text, title)
            + check_title_finance_pileup(title)
            + check_amount_scale(text)
            + check_dialogue_overload(text))

def quality_heuristics(text: str, *, word_count_min: int = 2000, word_count_max: int = 0,
                       word_count_tolerance_ratio: float = 1.15,
                       protected_terms=None, protagonist_names=None,
                       include_reader_checks: bool = False,
                       title: str = "") -> dict:
    wc = count_cjk_words(text)
    dup_paras = duplicate_paragraphs(text)
    rep_sents = repeated_sentences(text)
    profile = language_profile(text)
    issues: list[dict] = check_opening_completeness(text) + check_typos(
        text, protected_terms=protected_terms) + chapter_gate_issues(text, title)
    if include_reader_checks:
        issues += reader_experience_checks(text, protagonist_names=protagonist_names)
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
    # AI味/模板化：平台质量审核的确定性风险信号。风险>=60 判 major 返工，
    # 40-60 minor 留痕；只对足够长的正文判定，防短文本误报。
    if wc >= 1200:
        flavor = platform_precheck.analyze_ai_flavor(text)
        if flavor["risk_score"] >= 60:
            issues.append({"type": "模板化表达", "severity": "major",
                           "evidence": "AI味风险分 " + str(flavor["risk_score"]) + "：" + "；".join(flavor["evidence"][:3]),
                           "location": "全章",
                           "suggestion": "删套话词、句长拉开差距、对白口语化、加具体细节，不要每段同一种节奏"})
        elif flavor["risk_score"] >= 40:
            issues.append({"type": "模板化表达", "severity": "minor",
                           "evidence": "AI味风险分 " + str(flavor["risk_score"]) + "：" + "；".join(flavor["evidence"][:2]),
                           "location": "全章",
                           "suggestion": "通读改套话高频处，句式与段落节奏做变化"})
    if profile["dialogue_count"] == 0:
        issues.append({"type": "人物表现", "severity": "minor", "evidence": "全章没有人物对话",
                       "location": "全章", "suggestion": "增加符合人物身份的对话场景"})
    return {"word_count": wc, "duplicate_paragraphs": dup_paras, "repeated_sentences": rep_sents,
            "profile": profile, "issues": issues}


def check_duplicate_opening(text: str, prev_text: str,
                            prev_opening: str | None = None) -> list[dict]:
    """与上一章开头/结尾过度雷同检测。

    prev_opening 须传上一章开头原文（只传结尾 tail 时开头比对无从谈起）；
    未传时退化为用 prev_text 首段（兼容旧调用）。
    """
    issues = []
    cur_p = split_paragraphs(text)
    prev_p = split_paragraphs(prev_text or "")
    if prev_opening:
        prev_p = split_paragraphs(prev_opening)[:1] + prev_p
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
        # 豁免只认同句内的回忆/梦境标记：上一句写回忆、本句人物直接行动
        # 仍是矛盾，不能借邻句豁免
        if _MEMORY_CONTEXT.search(sent):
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


_CUSTODY_STATE = re.compile(
    r"被捕|逮捕|拘留|羁押|入狱|坐牢|看守所|监狱|被囚|关押|刑拘|"
    r"警方带走|被警方控制|收监")
_CUSTODY_SCENE = re.compile(
    r"看守所|审讯|探视|牢房|监狱|拘留所|隔着玻璃|律师会见|提审|"
    r"关押|羁押|囚室|铁窗|狱中|狱里")
_RELEASE_MARKERS = re.compile(
    r"获释|释放|取保|保释|出狱|刑满|逃脱|越狱|被放|无罪释放|"
    r"解除拘留|解除羁押|放出来|放了出来|重获自由|逃出|潜逃")
_INJURY_RECOVERY = re.compile(
    r"醒|苏醒|挣脱|逃|被扶|搀|抬|背|抱|推着|轮椅|康复|痊愈|伤愈|"
    r"找到|寻回|归来|回来")


def _custody_event_positions(text: str, name: str) -> list[int]:
    """正文内人物被捕/入狱事件位置（回忆语境不算当下羁押）。"""
    name_re = re.escape(name)
    pats = [
        re.compile(rf"{name_re}[^。！？\n]{{0,24}}"
                   r"(?:被捕|被逮捕|被警方逮捕|被警察逮捕|被公安机关逮捕|"
                   r"被拘留|被警方拘留|被羁押|被警方羁押|入狱|被警方带走|"
                   r"被警方控制|被刑拘|收监)"),
        re.compile(rf"(?:逮捕|抓捕|拘留|羁押|刑拘)(?:了)?{name_re}"),
        re.compile(rf"{name_re}[^。！？\n]{{0,16}}被关进"
                   r"(?:看守所|监狱|拘留所)"),
    ]
    positions = []
    for pat in pats:
        for m in pat.finditer(text or ""):
            lo = max((text.rfind(c, 0, m.start()) for c in "。！？\n"),
                     default=-1) + 1
            if _MEMORY_CONTEXT.search(text[lo:m.end()]):
                continue
            positions.append(m.end())
    return sorted(positions)


def custody_release_events(text: str, name: str) -> list[tuple[int, str]]:
    """正文/摘要内人物被捕与获释事件（位置, custody|release），按位置排序。

    全书扫描逐章推进人物羁押状态用：最新事件决定当前状态，
    获释后再被捕重新进入羁押（只看「出现过获释」会漏报）。
    获释须与人名同句邻近，避免他人获释替本人物洗白。
    """
    body = text or ""
    events = [(p, "custody") for p in _custody_event_positions(body, name)]
    name_re = re.escape(name)
    release_pats = [
        re.compile(rf"{name_re}[^。！？\n]{{0,20}}"
                   r"(?:获释|被释放|释放|取保候审|取保|保释|出狱|刑满|"
                   r"逃脱|越狱|被放|解除拘留|解除羁押|放出来|放了出来|"
                   r"重获自由|逃出|潜逃)"),
        re.compile(rf"(?:释放|放了|放出|放走)(?:了)?[^。！？\n]{{0,8}}"
                   rf"{name_re}"),
    ]
    for pat in release_pats:
        for m in pat.finditer(body):
            lo = max((body.rfind(c, 0, m.start()) for c in "。！？\n"),
                     default=-1) + 1
            if _MEMORY_CONTEXT.search(body[lo:m.end()]):
                continue
            events.append((m.end(), "release"))
    # 同一事件可能被两条获释模式重复命中：同位置附近同类只留一个
    events.sort()
    deduped: list[tuple[int, str]] = []
    for pos, kind in events:
        if deduped and deduped[-1][1] == kind and pos - deduped[-1][0] <= 24:
            continue
        deduped.append((pos, kind))
    return deduped


def detect_contradictions(text: str, ctx: dict) -> list[dict]:
    """针对人物当前状态、世界观规则做确定性矛盾筛查。

    被捕/羁押/入狱人物无释放交代自由行动（被捕后复活）判 major；
    羁押场景内说话（审讯/探视）与明确获释/逃脱不报；疑似笔法
    标待语义复审，不假装确定性判定。
    """
    issues: list[dict] = []
    characters = {c["name"]: c for c in ctx.get("characters", [])
                  if isinstance(c, dict) and c.get("name")}
    facts = [str(f) for f in (ctx.get("facts") or [])]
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
                               "needs_semantic_review": True,
                               "review_status": "待语义复审",
                               "suggestion": f"{name} 已死亡，正文以疑似/仿佛笔法写其行动，请明确标注为回忆/幻象或改写"})
            continue
        # 羁押来源三路：人物状态 / 前文事实 / 本章正文被捕事件
        custody = bool(_CUSTODY_STATE.search(state))
        if not custody:
            custody_facts = [f for f in facts
                             if name in f and _CUSTODY_STATE.search(f)]
            released_facts = [f for f in facts
                              if name in f and _RELEASE_MARKERS.search(f)]
            custody = bool(custody_facts) and not released_facts
        event_positions = _custody_event_positions(text, name)
        injured = bool(re.search(r"昏迷|重伤|瘫痪|失踪", state))
        if custody or event_positions:
            custody_events = custody_release_events(text, name)

            def _free_action(sent: str) -> bool:
                if _CUSTODY_SCENE.search(sent) or \
                        _RELEASE_MARKERS.search(sent):
                    return False
                idx = (text or "").find(sent)
                # 本章内与人名绑定的被捕/获释事件：行动前最新事件是
                # 获释（且其后未再被捕）算有交代，不限距离；
                # 最新事件是被捕则无交代（获释后又被捕仍算复活）
                prior = [(pos, kind) for pos, kind in custody_events
                         if idx >= 0 and pos <= idx]
                if prior:
                    if prior[-1][1] == "release":
                        return False
                    # 被捕后有获释交代（代词指代等未绑定人名的写法）
                    # 仍算交代；交代须在最后一次被捕之后
                    return not _RELEASE_MARKERS.search(
                        text[prior[-1][0]:idx])
                # 获释交代在紧邻前文（同段前 120 字）也算交代
                if idx > 0 and _RELEASE_MARKERS.search(
                        text[max(0, idx - 120):idx]):
                    return False
                # 本章被捕事件之后才算被捕后行动；事件之前的行动正常
                if event_positions and not custody:
                    if idx < 0 or idx < event_positions[0]:
                        return False
                    if _RELEASE_MARKERS.search(
                            text[event_positions[0]:idx]):
                        return False
                return True

            free = [s for s in direct if _free_action(s)]
            if free:
                issues.append({
                    "type": "人物一致性", "severity": "major",
                    "category": "continuity",
                    "evidence": free[0][:100],
                    "location": f"涉及人物「{name}」的段落",
                    "evidence_verified": True, "source": "deterministic",
                    "suggestion": f"{name} 已被捕/羁押，正文无获释/逃脱交代却自由行动或说话（被捕后复活），须补释放交代或改写为羁押场景"})
            elif ambiguous and any(_free_action(s) for s in ambiguous):
                issues.append({
                    "type": "人物一致性", "severity": "minor",
                    "category": "continuity",
                    "evidence": ambiguous[0][:100],
                    "location": f"涉及人物「{name}」的段落",
                    "needs_semantic_review": True,
                    "review_status": "待语义复审",
                    "suggestion": f"{name} 已被捕/羁押，正文疑似写其自由行动，请语义复审确认"})
        elif injured:
            # 豁免只认行动句本身/紧邻前文的苏醒康复交代，不再全章一词豁免
            def _recovered(sent: str) -> bool:
                if _INJURY_RECOVERY.search(sent):
                    return True
                idx = (text or "").find(sent)
                return idx > 0 and bool(_INJURY_RECOVERY.search(
                    text[max(0, idx - 120):idx]))

            free = [s for s in direct if not _recovered(s)]
            if free:
                issues.append({"type": "人物一致性", "severity": "major",
                               "evidence": free[0][:100],
                               "location": f"涉及人物「{name}」的段落",
                               "suggestion": f"{name} 当前状态为「{c.get('condition')}」，出场行动需交代原因或过渡"})
    # 2) 时间线冲突：正文明确写了早于已记录最新时间锚点的天数，且非倒叙语境。
    anchor_days = []
    for f in facts:
        for m in re.finditer(r"第([一二三四五六七八九十百两\d]+)天", f):
            d = _cn_to_int(m.group(1))
            if d is not None:
                anchor_days.append(d)
    if anchor_days:
        latest = max(anchor_days)
        for sent in re.split(r"[。！？!?\n]+", text or ""):
            for m in re.finditer(r"第([一二三四五六七八九十百两\d]+)天", sent):
                d = _cn_to_int(m.group(1))
                if d is not None and d < latest and not _MEMORY_CONTEXT.search(sent):
                    issues.append({"type": "时间线矛盾", "severity": "major",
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
                        "source_type": d.get("source_type") or "chapter",
                        "source_id": d.get("source_id") or d.get("chapter_id"),
                        "story_id": d.get("story_id"),
                        "overlap": round(c, 3), "contained_in_other": round(j, 3),
                        "score": round(max(c, j), 3)})
    results.sort(key=lambda r: r["score"], reverse=True)
    return {"compared": len(compare_docs), "top": results[:5],
            "max_score": results[0]["score"] if results else 0.0}


async def short_story_originality(db, text: str, *,
                                  threshold: float = 0.55,
                                  exclude_story_id: str | None = None) -> dict:
    """长篇原创性补短故事候选：与短故事库比对（短故事查长篇已有，
    长篇查短故事此前缺失，照抄短故事进长篇查不出）。

    按 shingle_hashes 索引取重合候选（聚合只回交集大小），存量无
    哈希短故事有限回退现算（最多 20 篇，不全量拉正文）；相似度超
    跨作品阈值或局部整段重合记确定性 major（类型与
    production.evaluate_originality 的硬阻断清单对齐）。
    返回 {similarity, compare_docs, issues, max_score}。
    """
    current_hashes = shingle_hashes(text)
    docs: list[dict] = []
    if current_hashes:
        match: dict = {"shingle_hashes": {"$in": current_hashes}}
        if exclude_story_id:
            match["_id"] = {"$ne": exclude_story_id}
        pipeline = [
            {"$match": match},
            {"$project": {"title": 1,
                          "overlap_count": {"$size": {"$setIntersection": [
                              "$shingle_hashes", current_hashes]}},
                          "hash_count": {"$size": {"$ifNull": [
                              "$shingle_hashes", []]}}}}]
        async for d in db.col("short_stories").aggregate(pipeline):
            docs.append({
                "chapter_id": d["_id"], "story_id": d["_id"],
                "source_type": "short_story", "source_id": d["_id"],
                "project_id": d["_id"], "chapter_number": None,
                "title": d.get("title") or "",
                "overlap_count": d.get("overlap_count", 0),
                "hash_count": d.get("hash_count", 0)})
        fallback_q: dict = {
            "content": {"$ne": ""},
            "$or": [{"shingle_hashes": {"$exists": False}},
                    {"shingle_hashes": []}, {"shingle_hashes": None}]}
        if exclude_story_id:
            fallback_q["_id"] = {"$ne": exclude_story_id}
        async for d in db.col("short_stories").find(
                fallback_q, {"title": 1, "content": 1}).limit(20):
            docs.append({
                "chapter_id": d["_id"], "story_id": d["_id"],
                "source_type": "short_story", "source_id": d["_id"],
                "project_id": d["_id"], "chapter_number": None,
                "title": d.get("title") or "",
                "shingle_hashes": shingle_hashes(d.get("content") or "")})
    sim = originality_similarity(text, docs, current_hashes)
    issues: list[dict] = []
    for s_ in sim["top"][:2]:
        if s_["score"] >= threshold:
            issues.append({
                "type": "短故事相似", "severity": "major",
                "evidence": f"与短故事《{s_['title']}》8-gram 重合度 {s_['score']}",
                "evidence_verified": True, "source": "deterministic",
                "suggestion": "改写与短故事高度相似的片段，避免重复发表"})
    for cand in sorted(docs, key=lambda d: -(d.get("overlap_count") or 0))[:3]:
        if not cand.get("overlap_count"):
            continue
        other = await db.col("short_stories").find_one(
            {"_id": cand.get("source_id")}, {"content": 1, "title": 1})
        if not other or not other.get("content"):
            continue
        loc = local_similarity(text, other["content"])
        if loc["longest_run"] >= 120 or loc["window_peak"] >= 0.8:
            issues.append({
                "type": "短故事局部相似", "severity": "major",
                "evidence": (f"与短故事《{other.get('title') or ''}》局部高度相似："
                             f"最长连续重合 {loc['longest_run']} 字，"
                             f"滑窗峰值 {loc['window_peak']}"),
                "location": "局部段落", "evidence_verified": True,
                "source": "deterministic",
                "suggestion": "改写局部照抄/高度相似段落"})
    return {"similarity": sim, "compare_docs": sim["top"],
            "issues": issues, "max_score": sim["max_score"]}


def merge_issues(*lists: list[dict]) -> list[dict]:
    """合并问题列表：只去完全相同条目，不丢同类型/同证据前缀的不同问题。"""
    out = []
    seen = set()
    for lst in lists:
        for it in lst or []:
            if not isinstance(it, dict):
                continue
            key = (it.get("type"), it.get("category"), it.get("severity"),
                   str(it.get("evidence") or ""), str(it.get("location") or ""),
                   str(it.get("suggestion") or ""), str(it.get("original") or ""),
                   str(it.get("replacement") or ""))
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


# ============ 审稿输出严格校验与 evidence 验真 ============
class ReviewValidationError(ValueError):
    """审稿模型输出畸形（未知 severity/risk、issues 非列表等）：fail-closed。"""


def strict_severity(value) -> str | None:
    """严格 severity：只认已知值，未知返回 None（不静默降 minor）。"""
    v = str(value or "").strip().lower()
    return _SEVERITY_MAP.get(v)


def strict_risk(value) -> str | None:
    v = str(value or "").strip().lower().removesuffix("风险").strip()
    return _RISK_MAP.get(v)


def validate_review_issues(raw, *, field: str = "issues") -> list[dict]:
    """校验审稿 issues/violations 结构；畸形抛 ReviewValidationError。

    fail-closed：未知 severity、非 dict 条目、evidence 非字符串等一律
    视为模型输出无效，由调用方重试/抛错，绝不降级放行。
    """
    if raw is None:
        raise ReviewValidationError(f"{field} 缺失")
    if not isinstance(raw, list):
        raise ReviewValidationError(f"{field} 不是列表")
    out = []
    for i, it in enumerate(raw):
        if not isinstance(it, dict):
            raise ReviewValidationError(f"{field}[{i}] 不是对象")
        sev = strict_severity(it.get("severity"))
        if sev is None:
            raise ReviewValidationError(
                f"{field}[{i}].severity 未知：{it.get('severity')!r}")
        for k in ("evidence", "suggestion", "location", "type", "category", "reason"):
            if k in it and it[k] is not None and not isinstance(it[k], str):
                raise ReviewValidationError(f"{field}[{i}].{k} 不是字符串")
        out.append({**it, "severity": sev})
    return out


def _normalize_for_evidence(s: str) -> str:
    return re.sub(r"[\s　]+", "", str(s or ""))


def verify_evidence(issues: list[dict], text: str) -> list[dict]:
    """evidence 验真：原文子串（容忍空白差异）才算有证据。

    每条标注 evidence_verified 与 evidence_offset（精确子串位置，
    仅空白差异命中时 offset 为规范化文本中的位置、evidence_offset_exact=False）。
    无证据的 major/critical 不计入封顶/硬阻断计数（防模型编造证据误杀），
    但条目保留留痕。
    """
    body = text or ""
    norm_body = _normalize_for_evidence(body)
    out = []
    for it in issues or []:
        item = dict(it)
        ev = str(item.get("evidence") or "").strip()
        # typo 类以 original 定位为准
        probe = str(item.get("original") or "").strip() if is_typo_issue(item) else ev
        idx = body.find(probe) if probe else -1
        if idx >= 0:
            item["evidence_verified"] = True
            item["evidence_offset"] = idx
            item["evidence_offset_exact"] = True
        elif probe and len(_normalize_for_evidence(probe)) >= 4:
            nidx = norm_body.find(_normalize_for_evidence(probe))
            item["evidence_verified"] = nidx >= 0
            item["evidence_offset"] = nidx if nidx >= 0 else None
            item["evidence_offset_exact"] = False
        else:
            item["evidence_verified"] = False
            item["evidence_offset"] = None
            item["evidence_offset_exact"] = False
        out.append(item)
    return out


def evidenced_major_count(issues: list[dict]) -> int:
    return sum(1 for i in issues or []
               if i.get("severity") == "major" and i.get("evidence_verified"))


# ============ 原创局部相似（滑窗 + 最长重合） ============
def _normalize_sim(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(s or ""))


def longest_common_run(a: str, b: str, k: int = 12) -> int:
    """两文本规范化后最长连续重合字符数（k-gram 定位 + 双向扩展）。"""
    na, nb = _normalize_sim(a), _normalize_sim(b)
    if len(na) < k or len(nb) < k:
        return 0
    pos: dict[str, list[int]] = {}
    for i in range(len(nb) - k + 1):
        pos.setdefault(nb[i:i + k], []).append(i)
    best = 0
    seen_pairs = set()
    for i in range(len(na) - k + 1):
        for j in pos.get(na[i:i + k], [])[:8]:
            # 向左扩展到起点，避免同一重合段重复计算
            x, y = i, j
            while x > 0 and y > 0 and na[x - 1] == nb[y - 1]:
                x -= 1
                y -= 1
            if (x, y) in seen_pairs:
                continue
            seen_pairs.add((x, y))
            length = 0
            while x + length < len(na) and y + length < len(nb) \
                    and na[x + length] == nb[y + length]:
                length += 1
            best = max(best, length)
    return best


def local_similarity(text: str, other_text: str, *, window: int = 240,
                     step: int = 120) -> dict:
    """局部相似：滑窗 8-gram 包含度峰值 + 最长连续重合。

    全章平均相似度低也可能整段照抄一节；窗口峰值/长重合能抓住局部抄袭，
    阈值判定在 production.evaluate_originality 侧。
    """
    body = text or ""
    other_hashes = set(shingle_hashes(other_text or "", 8))
    peak = 0.0
    peak_window = ""
    if other_hashes and len(body) >= 80:
        starts = list(range(0, max(1, len(body) - window + 1), step))
        if not starts or starts[-1] != max(0, len(body) - window):
            starts.append(max(0, len(body) - window))
        for st in starts:
            seg = body[st:st + window]
            seg_hashes = set(shingle_hashes(seg, 8))
            if not seg_hashes:
                continue
            score = len(seg_hashes & other_hashes) / len(seg_hashes)
            if score > peak:
                peak, peak_window = score, seg[:60]
    return {"window_peak": round(peak, 3), "window_evidence": peak_window,
            "longest_run": longest_common_run(body, other_text or "")}


# ============ 读者体验确定性检查 ============
_CONFLICT_MARKERS = re.compile(
    r"突然|忽然|却|竟|没想到|危机|危险|追|逃|打|杀|争|吵|质问|逼|拦|"
    r"发现|秘密|真相|决定|选择|拒绝|答应|威胁|警告|敲门|脚步|来人|出事|"
    r"[？?]|“[^”]{2,}”")
_ACTION_MARKERS = re.compile(
    r"走|跑|冲|站|坐|抬|推|拉|拿|放|转身|开口|说道|问道|喊|笑|哭|点头|"
    r"摇头|伸手|握|打|躲|追|停|看向|望向|决定|答应|拒绝")
_HOOK_MARKERS = re.compile(
    r"突然|忽然|却|竟|没想到|门外|脚步|敲门|来人|秘密|真相|危机|危险|"
    r"明日|明天|等着|还没|未完|……|—|[？?]|“[^”]{2,}”")
_FILLER_MARKERS = ["心中暗道", "不由得", "仿佛", "似乎", "好像", "宛如",
                   "一股莫名的", "说不出的", "不禁", "默默地", "静静地"]


def reader_experience_checks(text: str, protagonist_names=None) -> list[dict]:
    """读者体验确定性检查：开篇冲突/推进停滞/章末钩子/主角行动/注水。

    单项弱信号只记 minor 留痕；>=3 项同时命中汇总为 major 阻断返工。
    阈值刻意保守（多信号才阻断），防误伤正常章节。
    """
    body = (text or "").strip()
    wc = count_cjk_words(body)
    if wc < 800:
        return []  # 短章由字数检查处理，不叠加读者体验误报
    signals: list[dict] = []

    def _sig(kind: str, evidence: str, suggestion: str):
        signals.append({"type": "读者体验", "category": "reader_experience",
                        "severity": "minor", "evidence": evidence[:80],
                        "location": kind, "suggestion": suggestion,
                        "evidence_verified": True})

    opening = body[:600]
    if not _CONFLICT_MARKERS.search(opening):
        _sig("开篇冲突", opening[:60],
             "开篇 600 字内缺少冲突/悬念/对话信号，请尽早抛出矛盾或钩子")
    paras = split_paragraphs(body)
    if len(paras) >= 12:
        mid = paras[len(paras) // 3: 2 * len(paras) // 3] or paras
        stagnant = [p for p in mid
                    if not _ACTION_MARKERS.search(p) and "“" not in p]
        if mid and len(stagnant) / len(mid) >= 0.75:
            _sig("推进停滞", stagnant[0][:60] if stagnant else "",
                 "中段大面积无动作无对话，剧情推进停滞，请增加事件/冲突推进")
    ending = body[-400:]
    if not _HOOK_MARKERS.search(ending):
        _sig("章末钩子", ending[-60:],
             "章末缺少钩子/悬念信号，请以未决冲突、反转或新信息收尾")
    names = [str(n).strip() for n in (protagonist_names or []) if str(n).strip()]
    if names:
        acted = False
        for name in names:
            direct, _amb = _direct_action_sentences(body, name)
            if len(direct) >= 2:
                acted = True
                break
        mentions = sum(body.count(n) for n in names)
        if not acted and mentions < 5:
            _sig("主角行动", f"主角（{'/'.join(names)}）全章提及 {mentions} 次且缺少主动行动句",
                 "主角缺少主动行动/抉择，请让主角推动本章关键事件")
    filler = sum(body.count(f) for f in _FILLER_MARKERS)
    if wc and filler / max(1, wc / 1000) >= 14:
        _sig("注水", f"套话/填充词 {filler} 处（约 {filler / max(1, wc / 1000):.1f}/千字）",
             "填充性套话密度过高，请删减空洞抒情与重复心理描写")
    if len(signals) >= 3:
        kinds = "、".join(s["location"] for s in signals)
        signals.append({
            "type": "读者体验", "category": "reader_experience",
            "severity": "major", "evidence_verified": True,
            "evidence": f"读者体验多项弱信号同时命中：{kinds}",
            "location": "全章",
            "suggestion": "开篇/推进/钩子/主角行动/注水多项不达标，请整体返工提升可读性"})
    return signals


# ============ 番茄短故事确定性检查 ============
# 信号词只作确定性初筛：命中不证明钩子/反转写得好，未命中提示返工补强；
# 分级口径：开篇钩子与前30%解锁点缺失为 major（短故事完读/付费解锁的
# 核心结构），结尾/对话占比/注水弱信号为 minor，重复与段长硬伤 major。
_SHORT_HOOK_CONFLICT = re.compile(
    r"离婚|辞职|背叛|出轨|陷害|逼|威胁|警告|质问|争吵|打|杀|死|逃|追|拦|"
    r"破产|欠债|被赶|开除|退婚|悔婚|夺|抢|骗|瞒|藏|秘密|真相|危机|危险|"
    r"出事|来人|敲门|脚步|突然|忽然|却|竟|没想到|原来|重生|穿越|觉醒|系统")
_SHORT_UNLOCK = re.compile(
    r"原来|竟然|没想到|真相|秘密|身份|解锁|觉醒|系统|重生|穿越|证据|录音|"
    r"遗嘱|亲生|假的|不是[^。！？]{0,12}而是|反击|翻盘|底牌|马甲|掉马|"
    r"离婚|辞职|决裂|摊牌|揭穿|发现|得知|认出|想起|恢复记忆|能力|空间|"
    r"金手指|预知|读心|透视|签到|抽奖|面板|任务")
_SHORT_ENDING = re.compile(
    r"原来|竟然|没想到|最后|多年后|回头|门外|脚步|未完|……|—|[？?]|真相|"
    r"不是[^。！？]{0,12}而是|那封信|照片|名字|笑了|轻声|低声|转身|"
    r"新的人生|重新开始|再也没有|从此|余生|回环|当初|那一年|“[^”]{2,}”")


def _short_issue(kind: str, severity: str, evidence: str, location: str,
                 suggestion: str) -> dict:
    return {"type": kind, "category": "short_story", "severity": severity,
            "evidence": evidence[:120], "location": location,
            "suggestion": suggestion, "evidence_verified": True,
            "source": "deterministic"}


def short_story_checks(text: str, outline: list[dict] | None = None,
                       target_words: int = 0) -> list[dict]:
    """短故事结构确定性检查：开篇钩子/前30%解锁点/结尾反转留白/注水/段长。

    outline 为五段式大纲（每段含 target_words/unlock_point）；解锁点位置
    按段目标字数累计占比判定，同时查正文前30%是否有转折信号词。
    字数/重复段/错别字/首句完整性由 quality_heuristics 覆盖，调用方合并。
    """
    body = (text or "").strip()
    issues: list[dict] = []
    if not body:
        return [_short_issue("内容完整性", "major", "正文为空", "全篇",
                             "生成完整短故事正文后再审查")]
    wc = count_cjk_words(body)
    # --- 开篇 300 字钩子（严格投稿标准）：冲突/反转/疑问/危机/对白 ---
    opening = body[:300]
    hook_cats = 0
    if _SHORT_HOOK_CONFLICT.search(opening):
        hook_cats += 1
    if re.search(r"[？?]", opening):
        hook_cats += 1
    if re.search(r"“[^”]{2,}”|「[^」]{2,}」", opening):
        hook_cats += 1
    if hook_cats == 0:
        issues.append(_short_issue(
            "开篇钩子", "major", opening[:80], "开篇300字",
            "开篇300字内须抛出核心困境/冲突/反转并带对白或疑问（300-500字抛冲突为创作经验），"
            "不要以背景铺陈、景物描写开场"))
    elif hook_cats == 1:
        issues.append(_short_issue(
            "开篇钩子", "minor", opening[:80], "开篇300字",
            "开篇钩子信号偏弱，建议叠加核心困境+反转/疑问+对白，"
            "让读者在前500字知道主角面临什么、为什么必须看下去"))
    # --- 前30%解锁点：大纲标注位置 + 正文转折信号 ---
    segs = [s for s in (outline or []) if isinstance(s, dict)]
    if segs:
        total_target = sum(int(s.get("target_words") or 0) for s in segs) \
            or target_words or wc
        acc = 0
        unlock_at = None
        for s in segs:
            seg_words = int(s.get("target_words") or 0)
            if str(s.get("unlock_point") or "").strip() and unlock_at is None:
                unlock_at = (acc + seg_words) / total_target if total_target else 1.0
            acc += seg_words
        if unlock_at is None:
            issues.append(_short_issue(
                "解锁点", "major", "五段式大纲未标注 unlock_point", "大纲",
                "在大纲前30%（钩子/引入段）标注最强解锁点：身份/真相/能力/"
                "关系反转等让读者愿意继续付费或完读的关键信息"))
        elif unlock_at > 0.30 + 1e-9:
            issues.append(_short_issue(
                "解锁点", "major",
                f"大纲首个解锁点落在约 {unlock_at:.0%} 处，晚于前30%",
                "大纲",
                "把最强解锁点提前到全文前30%以内，后段只做推进与爆发，"
                "不要把核心反转全部压到结尾"))
    front = body[:max(300, int(len(body) * 0.30))]
    if wc >= 3000 and not _SHORT_UNLOCK.search(front):
        issues.append(_short_issue(
            "解锁点", "major", front[:80], "正文前30%",
            "正文前30%未检出解锁/转折信号（真相、身份、能力、证据、"
            "摊牌等），请把大纲解锁点写进正文并让主角处境发生实质变化"))
    # --- 结尾反转/留白/回环 ---
    ending = body[-800:]
    if wc >= 3000 and not _SHORT_ENDING.search(ending):
        issues.append(_short_issue(
            "结尾反转", "major", ending[-80:], "结尾800字",
            "结尾须有反转、留白或回环（呼应开篇意象/一句新信息改变"
            "前文理解），不要平铺直叙收尾或只做总结"))
    # --- 注水：填充套话密度、对话占比异常 ---
    filler = sum(body.count(f) for f in _FILLER_MARKERS)
    per_1k = filler / max(1.0, wc / 1000)
    if per_1k >= 25:
        issues.append(_short_issue(
            "注水", "major", f"填充套话 {filler} 处（约 {per_1k:.1f}/千字）",
            "全篇", "删减空洞抒情与重复心理描写，用事件、对白与信息变化推进；"
                    "水字数、重复内容可能取消激励"))
    elif per_1k >= 14:
        issues.append(_short_issue(
            "注水", "minor", f"填充套话 {filler} 处（约 {per_1k:.1f}/千字）",
            "全篇", "填充性套话偏多，建议删减空洞抒情，短句短段推进"))
    profile = language_profile(body)
    if wc >= 6000 and profile["dialogue_count"] == 0:
        issues.append(_short_issue(
            "对话占比", "minor", "全篇没有人物对话", "全篇",
            "短故事以对白推进冲突，对白独立成段；无对白易显梗概化"))
    elif profile["dialogue_ratio"] >= 0.75:
        issues.append(_short_issue(
            "对白过载", "major",
            f"对话占比约 {profile['dialogue_ratio']:.0%}，叙述与动作不足",
            "全篇", "对白过载，补动作、场景与信息变化，避免通篇聊天凑字"))
    elif profile["dialogue_ratio"] > 0.65:
        issues.append(_short_issue(
            "对话占比", "minor",
            f"对话占比约 {profile['dialogue_ratio']:.0%}，叙述与动作不足",
            "全篇", "对白占比过高，补动作、场景与信息变化，避免通篇聊天凑字"))
    elif wc >= 6000 and 0 < profile["dialogue_ratio"] < 0.02:
        issues.append(_short_issue(
            "对话占比", "minor",
            f"对话占比约 {profile['dialogue_ratio']:.1%}，对白过少",
            "全篇", "增加关键冲突对白并独立成段，提升短剧/漫剧改编的场景感"))
    # --- 段长（与 quality_heuristics 同口径，调用方合并去重） ---
    paras = split_paragraphs(body)
    huge = [i + 1 for i, p in enumerate(paras) if len(p) > 800]
    if huge or (wc >= 2000 and profile["avg_paragraph_len"] > 300):
        ev = (f"第 {huge[:3]} 段单段超过 800 字" if huge else
              f"平均段长 {profile['avg_paragraph_len']} 字、仅 {len(paras)} 段")
        issues.append(_short_issue(
            "章节结构", "major", ev, "段落结构",
            "重新分段：短句短段、每段1-3句、通常不超过200字，"
            "对白独立成段，段间空行分隔"))
    return issues


# ---------------- 章节标题唯一性与情节重复（发布预检） ----------------
# 改名口径（Qin 定版）：重复标题保留最早章，后续章标题=原标题+冒号+
# 本章差异化后缀，后缀写本章实际进展（如《断剑维修局的杀猪盘：并将其逮捕》），
# 禁止（二）/（续2）/序号这类敷衍后缀。
_PROGRESS_VERBS = (
    "逮捕", "抓获", "揭露", "识破", "反击", "反杀", "夺回", "夺下", "攻破",
    "拿下", "查清", "查明", "曝光", "对峙", "决裂", "翻盘", "逆转", "逃脱",
    "突围", "清算", "讨回", "逼退", "击溃", "破局", "收网", "落网", "伏诛",
    "认罪", "招供", "翻供", "潜入", "夜探", "追查", "追踪", "拦截", "营救",
    "救下", "保住", "守住", "赢下", "签下", "谈成", "拒绝", "离开", "归来",
    "现身", "出手", "摊牌", "对质", "审问", "搜查", "封锁", "接管", "交接",
    "推演", "算出", "发现", "找到", "拿到", "交出", "送出", "带走", "留下",
)
_GENERIC_SEG = ("本章", "这一章", "故事", "剧情", "继续", "然后", "之后",
                "开始", "进行", "发展", "推进", "讲述", "描写", "主要")


def normalize_chapter_title(title: str) -> str:
    """标题归一：去「第N章」前缀、标点与空白，番茄判重口径保守对齐。"""
    t = re.sub(r"^\s*第\s*[\d一二三四五六七八九十百千]+\s*章\s*[:：、.\-]?\s*",
               "", str(title or ""))
    return re.sub(r"[\s，。！？、；：「」『』《》〈〉\"\'“”‘’·—\-_（）()【】\[\]]+",
                  "", t).lower()


def _clean_suffix(seg: str, base_norm: str) -> str:
    """清洗候选后缀：去引号/语气词/主语套话，截到标题可用长度。"""
    seg = re.sub(r"[《》「」『』“”‘’\"']", "", str(seg or "")).strip()
    seg = re.sub(r"^(?:本章|这一章|章节)(?:讲述|描写|主要讲)?[:：]?", "", seg)
    seg = re.sub(r"^(?:他|她|他们|她们|主角|众人)(?=[\u4e00-\u9fff])", "", seg)
    seg = seg.strip(" 。，；：、·—-")
    if not (4 <= len(seg) <= 18):
        return ""
    norm = normalize_chapter_title(seg)
    if not norm or norm in base_norm or base_norm in norm:
        return ""
    if any(seg.startswith(g) and len(seg) - len(g) < 4
           for g in _GENERIC_SEG):
        return ""
    return seg


def _suffix_candidates(chapter: dict, base: str) -> list[str]:
    """确定性提取本章差异化后缀：关键事件>摘要>目标>场景>正文首尾句。

    无模型可用时的兜底也走这里——取本章实际进展短语，不加序号。
    """
    base_norm = normalize_chapter_title(base)
    texts: list[str] = []

    def push(v):
        if isinstance(v, str) and v.strip():
            texts.append(v)
        elif isinstance(v, dict):
            for k in ("event", "summary", "description", "title", "goal",
                      "name", "location"):
                if v.get(k):
                    texts.append(str(v[k]))
        elif isinstance(v, (list, tuple)):
            for item in v:
                push(item)

    for field in ("key_events", "events", "summary", "goal",
                  "outline_summary", "ending_hook", "scenes"):
        push(chapter.get(field))
    content = str(chapter.get("content") or "")
    if content:
        paras = [p.strip() for p in re.split(r"\n+", content) if p.strip()]
        if paras:
            texts += [paras[-1], paras[0]]  # 结尾进展优先于开篇
    scored: list[tuple[int, int, int, str]] = []
    seen: set[str] = set()
    for order, text in enumerate(texts):
        parts = [part for seg in re.split(r"[。！？；\n]", text)
                 for part in re.split(r"[，、：:]", seg)]
        for pos, part in enumerate(parts):
                cand = _clean_suffix(part, base_norm)
                if not cand or cand in seen:
                    continue
                seen.add(cand)
                score = 0
                if any(v in cand for v in _PROGRESS_VERBS):
                    score += 3
                # 同分时靠后的分句多为本章结果/进展，优先于起因
                scored.append((-score, order, -pos, cand))
    scored.sort()
    return [c for _s, _o, _p, c in scored]


def suggest_unique_title(chapter: dict, taken_titles: list[str]) -> str:
    """重复标题改名：原标题+冒号+本章差异化后缀，全书唯一。

    后缀写本章实际进展（关键事件/摘要/正文提取）；与已有标题冲突时
    迭代下一个后缀或组合两个进展短语，禁止（二）/序号敷衍后缀。
    """
    base = re.sub(r"^\s*第\s*[\d一二三四五六七八九十百千]+\s*章\s*[:：、.\-]?\s*",
                  "", str(chapter.get("title") or "")).strip() or "未命名章节"
    taken = {normalize_chapter_title(t) for t in taken_titles}
    suffixes = _suffix_candidates(chapter, base)
    candidates = [f"{base}：{s}" for s in suffixes]
    # 单后缀全冲突时组合两个不同进展短语再迭代
    for i, s1 in enumerate(suffixes[:6]):
        for s2 in suffixes[i + 1:8]:
            if s2 not in s1 and s1 not in s2:
                candidates.append(f"{base}：{s1}，{s2}")
    for cand in candidates:
        if len(cand) <= 40 and normalize_chapter_title(cand) not in taken:
            return cand
    # 无任何内容可提取（空章）：用进展描述池按章号错开，仍不加序号后缀
    pool = ("局势再变", "暗流涌动", "真相逼近", "风波再起", "棋局翻转",
            "危机临门", "转机出现", "旧账重提")
    start = int(chapter.get("chapter_number") or 0) % len(pool)
    for i in range(len(pool)):
        cand = f"{base}：{pool[(start + i) % len(pool)]}"
        if len(cand) <= 40 and normalize_chapter_title(cand) not in taken:
            return cand
    return f"{base}：局势再变"[:40]


def duplicate_title_groups(chapters: list[dict]) -> list[dict]:
    """全书重复标题分组：保留最早章，后续章给冒号差异化后缀改名建议。

    建议标题彼此互斥：已生成的建议计入占用，避免两章改出同名。
    已发布章只给建议（published=True），由作者去平台后台改。
    """
    by: dict[str, list[dict]] = {}
    for c in sorted(chapters, key=lambda x: x.get("chapter_number") or 0):
        key = normalize_chapter_title(c.get("title") or "")
        if key:
            by.setdefault(key, []).append(c)
    taken = [c.get("title") or "" for c in chapters]
    groups = []
    for key, rows in by.items():
        if len(rows) < 2:
            continue
        suggestions = []
        for c in rows[1:]:
            sug = suggest_unique_title(
                c, [t for t in taken
                    if normalize_chapter_title(t) != key] +
                [s["suggested_title"] for s in suggestions])
            suggestions.append({
                "chapter_id": c.get("_id"),
                "chapter_number": c.get("chapter_number"),
                "old_title": c.get("title") or "",
                "suggested_title": sug,
                "published": c.get("status") == "PUBLISHED"})
            taken.append(sug)
        groups.append({
            "normalized_title": key,
            "title": rows[0].get("title") or "",
            "keep_chapter": rows[0].get("chapter_number"),
            "chapters": [{"chapter_id": c.get("_id"),
                          "chapter_number": c.get("chapter_number"),
                          "title": c.get("title") or "",
                          "status": c.get("status") or ""} for c in rows],
            "rename_suggestions": suggestions,
        })
    return groups


def plot_repeat_pairs(chapters: list[dict], *, threshold: float = 0.18,
                      limit: int = 20) -> list[dict]:
    """跨章情节重复：8-gram 包含度 + 同标题/同事件关键词，报告相似度。

    同骗局同事件重演即使文字改写，标题相同或关键词高度重合也会命中；
    阈值低于整段搬运（0.5），只作预检报告不自动判死。
    """
    rows = [c for c in chapters if (c.get("content") or "").strip()]
    rows.sort(key=lambda x: x.get("chapter_number") or 0)
    shingle_sets = {c["_id"]: shingles(c.get("content") or "", 8)
                    for c in rows}
    pairs = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            sim = max(containment(shingle_sets[a["_id"]], shingle_sets[b["_id"]]),
                      containment(shingle_sets[b["_id"]], shingle_sets[a["_id"]]))
            same_title = bool(normalize_chapter_title(a.get("title") or "")) and \
                normalize_chapter_title(a.get("title") or "") == \
                normalize_chapter_title(b.get("title") or "")
            if sim >= threshold or (same_title and sim >= 0.05):
                pairs.append({
                    "chapter_a": a.get("chapter_number"),
                    "chapter_b": b.get("chapter_number"),
                    "title_a": a.get("title") or "",
                    "title_b": b.get("title") or "",
                    "similarity": round(sim, 3),
                    "same_title": same_title,
                    "level": "高" if sim >= 0.5 else "中" if sim >= 0.3 else "低",
                    "note": (f"第{a.get('chapter_number')}章与"
                             f"第{b.get('chapter_number')}章相似度 {sim:.2f}"
                             + ("，且标题相同，疑似同事件重演" if same_title
                                else "，疑似重复情节/段落"))})
    pairs.sort(key=lambda p: -p["similarity"])
    return pairs[:limit]


def _event_phrases(chapter: dict) -> list[str]:
    """章节事件短语：关键事件/摘要拆句归一，供重复事件组判定。"""
    texts: list[str] = []

    def push(v):
        if isinstance(v, str) and v.strip():
            texts.append(v)
        elif isinstance(v, dict):
            for k in ("event", "summary", "description", "title", "goal"):
                if v.get(k):
                    texts.append(str(v[k]))
        elif isinstance(v, (list, tuple)):
            for item in v:
                push(item)

    for field in ("key_events", "events"):
        push(chapter.get(field))
    phrases = []
    for text in texts:
        for part in re.split(r"[。！？；\n，、]", text):
            norm = re.sub(r"[\s，。！？、；：「」『』《》\"'“”‘’·—\-_（）()]+",
                          "", part).lower()
            if len(norm) >= 8:
                phrases.append(norm)
    return phrases


def duplicate_event_groups(chapters: list[dict]) -> list[dict]:
    """重复事件组：同事件短语跨章重演 / 内容高度相似连成组。

    确定性硬组（hard=True，发布预检阻断）：同一关键事件短语在
    非相邻章或 >=3 章重演；内容相似度 >=0.5 的对；>=3 章相似连通组。
    中等相似（0.18-0.5）只标待语义复审，不假装判定为重复事件。
    """
    rows = sorted([c for c in chapters if isinstance(c, dict)],
                  key=lambda x: x.get("chapter_number") or 0)
    groups: list[dict] = []
    # 1) 同一关键事件短语跨章重演
    by_phrase: dict[str, list[dict]] = {}
    for c in rows:
        for phrase in set(_event_phrases(c)):
            by_phrase.setdefault(phrase, []).append(c)
    seen_sets: set[tuple] = set()
    for phrase, hits in by_phrase.items():
        if len(hits) < 2:
            continue
        nums = tuple(c.get("chapter_number") for c in hits)
        if nums in seen_sets:
            continue
        seen_sets.add(nums)
        adjacent_only = len(hits) == 2 and \
            abs((nums[1] or 0) - (nums[0] or 0)) == 1
        hard = not adjacent_only
        groups.append({
            "kind": "same_event_phrase", "hard": hard,
            "level": "高" if hard else "中",
            "chapters": list(nums),
            "needs_semantic_review": not hard,
            "note": (f"第{'、'.join(str(n) for n in nums)}章关键事件"
                     f"重复同一事件「{phrase[:30]}」"
                     + ("，疑似同事件重演" if hard
                        else "，相邻章可能是承接复述，待语义复审")),
        })
    # 2) 内容相似连通组
    pairs = plot_repeat_pairs(rows, threshold=0.18, limit=100)
    parent: dict = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    strong_pairs = []
    for pair in pairs:
        a, b = pair["chapter_a"], pair["chapter_b"]
        if pair["similarity"] >= 0.3:
            parent[find(a)] = find(b)
            strong_pairs.append(pair)
    comps: dict = {}
    for pair in strong_pairs:
        for n in (pair["chapter_a"], pair["chapter_b"]):
            comps.setdefault(find(n), set()).add(n)
    for members in comps.values():
        nums = tuple(sorted(members))
        if nums in seen_sets:
            continue
        max_sim = max(p["similarity"] for p in strong_pairs
                      if p["chapter_a"] in members
                      and p["chapter_b"] in members)
        hard = max_sim >= 0.5 or len(members) >= 3
        seen_sets.add(nums)
        groups.append({
            "kind": "similar_content_group", "hard": hard,
            "level": "高" if hard else "中",
            "chapters": list(nums), "similarity": max_sim,
            "needs_semantic_review": not hard,
            "note": (f"第{'、'.join(str(n) for n in nums)}章内容高度"
                     f"相似成组（最高相似度 {max_sim:.2f}）"
                     + ("，疑似重复事件组" if hard
                        else "，待语义复审确认是否为重复事件")),
        })
    groups.sort(key=lambda g: (not g["hard"], g["chapters"]))
    return groups[:20]
