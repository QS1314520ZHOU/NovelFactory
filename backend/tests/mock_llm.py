"""测试用 OpenAI 兼容模拟模型服务：支持失败注入、能力探测、流式、工具调用、按任务标记返回确定性 JSON。
仅用于自动化测试，不参与生产逻辑。"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

app = FastAPI()

TIMES = ["天刚蒙蒙亮", "清晨的雾气还没散", "日头偏西的时候", "午后的蝉声正密", "黄昏将尽", "入夜不久",
         "子时刚过", "暴雨停歇的间隙", "雨后初晴的上午", "炊烟升起的傍晚", "灯会散去的深夜", "霜降后的清早"]
PLACES = ["旧书铺", "祠堂偏门", "铁匠铺", "河堤", "旧井旁", "石桥下", "码头仓库", "药铺后院", "当铺门口",
          "茶楼二层", "染坊晒场", "粮仓侧门", "渡口栈桥", "钟楼台阶", "盐仓后巷"]
PEOPLE = ["苏晚", "老周", "更夫", "船老大", "药铺伙计", "卖炭翁", "守祠人", "铁匠", "货郎", "账房先生",
          "捕快", "茶博士", "渡船老汉", "染坊掌柜"]
OBJECTS = ["泛黄的地图", "青铜铃铛", "油布薄册", "半枚铜钱", "褪色红绳", "折成方形的纸条", "半张契纸", "乌木算盘",
           "刻字的铜环", "缺角的茶盏", "磨损的令牌", "暗红的绳结", "残破的船票", "陈旧的罗盘", "发潮的账本",
           "带泥的木匣", "生锈的钥匙", "撕碎的灯笼纸", "描红的名册", "棱角磨圆的砚台"]
LINES = ["今晚子时之前，谁也别去开那扇偏门", "这东西不该出现在镇上，你从哪儿弄来的", "先别声张，把灯挪近一点让我看清楚",
         "码头上那批货，账面上少了整整三成", "有人比我们早到一步，脚印还是湿的", "钥匙只有一把，别找错了地方",
         "三十年前那桩旧事，知道内情的只剩两个人", "你听，更鼓的节奏和昨天不一样", "把这张图收好，天亮了再拿出来",
         "他留下的记号，只有自家人认得出来", "别碰供桌上的茶，先看看地砖的缝", "这份名单上的名字，我认得一半",
         "雨停之后，渡口会来一条没有旗号的船", "你记住，祠堂后墙的第三块砖是松的", "若我明早没回来，就把匣子交给掌柜"]
DETAILS = ["门缝里透出一道细长的天光", "桌角的油灯芯结了一小朵灯花", "檐下的雨水顺着瓦当连成一线", "石阶上的青苔被人踩掉了一片",
           "巷子深处传来两声咳嗽", "墙上挂着的旧历被风掀起了角", "供桌上的香灰落成一小堆", "河面上漂着半截断桨",
           "窗纸破了一个指尖大的洞", "门槛上留着半个模糊的泥印", "远处传来货郎摇鼓的闷响", "墙根下的蟋蟀忽然不叫了"]
TEMPLATES = [
    "{t}，{p1}沿着{pl1}外的青石路慢慢走，手里提着{o1}，时不时停下来听一听身后的动静。{d}。",
    "{p1}把{o1}放在{pl1}的柜台边，转头对{p2}说：“{line}。”{d}，两人一时都没有再开口。",
    "“{line}。”{p2}一边应着，一边把{o1}往袖子里塞了塞，眼神却飘向{pl1}的方向。{d}。",
    "{pl1}的门轴发出低哑的响声，{p1}侧身进去，发现{o1}不知被谁摆在了最显眼的木桌上。{d}。",
    "雨点打在{pl1}的瓦片上，{p1}和{p2}压低声音商量了几句，最后决定先去{pl2}看个究竟。{d}。",
    "{p1}在{pl1}的角落里找到{o1}，用指尖抹去上面的灰，又对着光看了许久，才把它递给{p2}。{d}。",
    "两人绕过{pl1}，沿着河堤往{pl2}走，{d}，脚下的石板被雨水洗得发亮。",
    "{p1}忽然停住脚步，指了指{pl1}檐下挂着的一串铜铃，低声说：“{line}。”{d}。",
    "夜色压下来的时候，{p1}独自守在{pl1}，把{o1}摊在膝上，一页一页地翻看，连呼吸都放轻了。{d}。",
    "“{line}。”{p1}把{o1}重新包好，藏进怀里，又回头看了一眼{pl1}的方向，才快步走进雨里。{d}。",
    "{p2}从{pl1}出来时，天边刚露出一线鱼肚白，{d}，他把{o1}交给{p1}，什么话也没多说。",
    "{pl1}里静得只听见灯花爆开的轻响，{p1}和{p2}围着{o1}坐了半宿，终于在天亮前理出了头绪。{d}。",
]


def _gen_content(chapter: int, salt: int = 0) -> str:
    """按章节号程序化生成互不雷同的正文；不含“林砚/陆沉”与“第X天”，避免干扰确定性矛盾检测。"""
    import random
    rng = random.Random(chapter * 10007 + salt * 97 + 13)
    paras = []
    for i in range(46):
        tpl = TEMPLATES[(i + rng.randrange(len(TEMPLATES))) % len(TEMPLATES)]
        pl1 = rng.choice(PLACES)
        pl2 = rng.choice([x for x in PLACES if x != pl1])
        p1 = rng.choice(PEOPLE)
        p2 = rng.choice([x for x in PEOPLE if x != p1])
        text = tpl.format(t=rng.choice(TIMES), pl1=pl1, pl2=pl2, p1=p1, p2=p2,
                          o1=rng.choice(OBJECTS), o2=rng.choice(OBJECTS), line=rng.choice(LINES), d=rng.choice(DETAILS))
        paras.append(text)
    return "\n\n".join(paras)


def clean_content(chapter: int) -> str:
    return _gen_content(chapter)


def bad_content(chapter: int) -> str:
    """含重复段落与剧情漏洞的草稿，用于验证自动返工。"""
    base = clean_content(chapter)
    dup = "苏晚把短刃重新系紧，回头看了一眼老周，两人谁也没有再说话，只有雨声在屋檐下不停回响。"
    hole = "就在这一刻，已经被关进地牢的陆沉忽然出现在旧井旁，笑着说他从来没有离开过青石镇。"
    return base + "\n\n" + dup + "\n\n" + hole + "\n\n" + dup + "\n\n" + hole


def short_contradiction_content(chapter: int) -> str:
    """人为制造人物设定与时间线冲突的章节（用于测试5）。"""
    base = clean_content(chapter)
    return (base + "\n\n" + "林砚笑道：“矛盾测试，我这就去把井盖掀开。”他大步走到井边，抬手推开了木板。"
            "\n\n" + "墙上的更漏明明写着第9天，可镇上的人都说今天是第1天，谁也说不清哪个是真的。")


class MockState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.fail_models: dict[str, int] = {}
        self.prompts: list[dict] = []
        self.counts: dict[str, int] = {}
        self.quality_queue: list[dict] = []
        self.draft_queue: list[str] = []
        self.revise_queue: list[str] = []
        self.compliance_queue: list[dict] = []
        self.originality_queue: list[dict] = []
        self.bodies: list[dict] = []
        self.reject_thinking_models: set[str] = set()
        self.reject_reasoning_effort_models: set[str] = set()
        self.empty_models: set[str] = set()
        self.delay_models: dict[str, float] = {}
        self.large_models: set[str] = set()
        self.memory_queue: list = []
        self.characters_queue: list = []
        self.finish_reason_queue: list[str] = []

    def pop_or(self, queue_name: str, default: Any) -> Any:
        q = getattr(self, queue_name)
        return q.pop(0) if q else default


STATE = MockState()


def _marker(system: str) -> str:
    m = re.search(r"【任务:(\w+)】", system or "")
    return m.group(1) if m else "unknown"


def _chapter_number(user: str) -> int:
    m = re.search(r"第\s*(\d+)\s*章", user)
    return int(m.group(1)) if m else 1


def _scores(v: int) -> dict:
    keys = ["plot_advance", "character", "language", "scene_detail", "readability", "coherence"]
    return {k: v for k in keys}


def _json_resp(content: str, prompt_tokens: int, completion_tokens: int,
               finish_reason: str = "stop") -> JSONResponse:
    return JSONResponse({
        "id": "mock-cmpl", "object": "chat.completion", "model": "mock",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens}})


def _build_answer(marker: str, user: str, system: str) -> Any:
    ch = _chapter_number(user)
    if marker == "market_report":
        return {
            "title": "2026年公开市场题材趋势报告", "period": "近90天", "summary": "真实数据表明都市脑洞与规则怪谈类公开作品数量较多，需走差异化路线。",
            "hot_genres": [
                {"genre": "悬疑脑洞", "heat": 86, "trend": "上升", "evidence": "公开榜单中悬疑脑洞条目占比最高"},
                {"genre": "都市异能", "heat": 74, "trend": "平稳", "evidence": "条目数量稳定但竞争拥挤"},
            ],
            "reader_preferences": [{"preference": "强钩子开篇", "evidence": "公开评价中高频出现“节奏快”"}],
            "competition_analysis": {"overview": "都市异能竞争最激烈，悬疑脑洞仍有细分空间", "saturated_genres": ["都市异能"], "opportunities": ["悬疑+民俗"]},
            "homogenization_risks": ["跟风设定同质化严重"], "topic_suggestions": [{"genre": "悬疑脑洞", "direction": "民俗悬疑+规则推理", "reason": "竞争相对较小"}],
            "confidence": 0.72,
        }
    if marker == "topic_candidates":
        cands = []
        for i in range(10):
            base = 95 - i * 3
            cands.append({
                "title": f"原创方向{i + 1}：青石镇的第{i + 1}封信", "genre": "悬疑脑洞" if i % 2 == 0 else "都市异能",
                "premise": f"第{i + 1}个原创故事方向：主角意外收到来自未来的信，被迫卷入一场跨越三十年的谜案。",
                "core_conflict": "真相与安全的对立", "protagonist": f"主角{i + 1}", "hook": f"开篇钩子{i + 1}",
                "originality_notes": "原创世界观与人物关系，未参考具体作品", "target_audience": "18-35岁读者",
                "scores": {"market_heat": base, "competition": base - 2, "expandability": base - 1, "opening_appeal": base, "originality": base - 3, "compliance_safety": 92},
                "rationale": f"综合评估排名第{i + 1}的原创方向",
            })
        return {"candidates": cands}
    if marker == "novel_plan":
        return {
            "core_positioning": "民俗悬疑+规则推理的长篇连载", "core_conflict": "主角追查青铜钥匙真相与幕后势力掩盖历史之间的冲突",
            "story_direction": "从青石镇的小谜案逐步揭开横跨三十年的商队秘密", "opening_hook": "一封来自未来的信与一把打不开的青铜钥匙",
            "pacing_strategy": "前三章连续抛出钩子，每五章一个阶段高潮", "style_guide": "冷峻克制的第三人称限知视角，短句推进，对话贴合人物身份",
            "total_outline": "第一卷：青石镇谜案（1-30章）；第二卷：旧码头暗渠（31-80章）；第三卷：商队名单（81-150章）；第四卷：真相与抉择（151-200章）",
            "target_chapters": 200,
            "main_arc": {"title": "青铜钥匙之谜", "description": "主角追查青铜钥匙与商队名单的真相", "stages": [
                {"name": "青石镇谜案", "chapters": "1-30", "summary": "主角在青石镇发现青铜钥匙与旧井秘密"},
                {"name": "旧码头暗渠", "chapters": "31-80", "summary": "追查暗渠与商队旧事"},
                {"name": "商队名单", "chapters": "81-150", "summary": "名单背后的势力浮出水面"},
                {"name": "真相与抉择", "chapters": "151-200", "summary": "最终对决与抉择"}]},
            "sub_arcs": [{"title": "苏晚的身世", "description": "苏晚寻找失踪父亲留下的线索", "chapters": "1-90"},
                         {"title": "陆家的账本", "description": "陆家账本牵扯出的旧案", "chapters": "40-120"}],
            "volume_plan": [{"volume": 1, "title": "青石镇谜案", "chapters": "1-30", "summary": "开篇卷"}],
        }
    if marker == "world_bible":
        return {
            "world_background": "故事发生在架空现代背景下的江南古镇青石镇，古镇保留着旧码头、祠堂与商队遗迹，表面平静，暗地里各方势力为旧商队遗产角力。",
            "power_system": "无超自然力量，核心是规则推理与情报博弈；青铜钥匙与水道图是关键道具。",
            "rules": [
                {"name": "信息不对称", "description": "任何秘密至少由两方分别掌握一半", "limits": "不存在全知角色，主角只能通过线索逐步拼凑真相"},
                {"name": "旧井规则", "description": "旧井暗道只在子时开启，且需要青铜钥匙", "limits": "钥匙只有一把，无法复制，强拆会触发塌方"},
            ],
            "locations": [{"name": "青石镇", "description": "故事主舞台", "significance": "几乎所有线索都源于此地"},
                          {"name": "旧井", "description": "通向旧码头暗渠的入口", "significance": "核心谜团入口"}],
            "organizations": [{"name": "陆家商队", "description": "三十年前的商队组织", "significance": "名单的来源", "stance": "已没落但余党仍在"},
                             {"name": "青石镇商会", "description": "把持镇上生意的组织", "significance": "掩盖真相的既得利益者", "stance": "敌对"}],
            "history": [{"time": "三十年前", "event": "商队最后一次出航后全体失踪", "impact": "留下名单与青铜钥匙"},
                        {"time": "三年前", "event": "旧码头暗渠被紧急封死", "impact": "知情人被清退"}],
            "society": "古镇熟人社会，消息传播快但真相被层层掩盖", "style_guide": "冷峻克制，环境描写服务于氛围与线索",
            "unresolved_conflicts": ["名单上被划去的三个名字是谁", "苏晚父亲失踪与商队的关系"],
        }
    if marker == "characters":
        if STATE.characters_queue:
            return STATE.characters_queue.pop(0)
        return {
            "characters": [
                {"name": "林砚", "role": "主角", "gender": "男", "age": "24", "identity": "旧书铺学徒",
                 "appearance": "清瘦，左眉有一道浅疤，常穿洗得发白的灰布衫", "personality": "冷静、执拗、观察力强，不轻易信任他人",
                 "motivation": "查明师父失踪的真相，活下去", "speech_style": "话少，句子短，习惯用反问回应质疑",
                 "abilities": "过目不忘、擅长整理旧档案", "flaws": "过于独断，容易把自己置于险境", "growth_arc": "从独来独往到学会信任同伴",
                 "importance": 10, "initial_state": {"location": "青石镇旧书铺", "condition": "正常", "goal": "追查师父失踪线索"}},
                {"name": "苏晚", "role": "配角", "gender": "女", "age": "22", "identity": "走街串巷的旧货商",
                 "appearance": "利落短发，袖中常藏一把短刃", "personality": "爽利、机敏、嘴硬心软", "motivation": "寻找父亲留下的青铜钥匙",
                 "speech_style": "语速快，爱用俗语和调侃，谈判时寸步不让", "abilities": "开锁、辨认可疑旧物", "flaws": "贪财，遇事容易冲动",
                 "growth_arc": "从只顾自己到愿意为同伴冒险", "importance": 8, "initial_state": {"location": "青石镇东街", "condition": "正常", "goal": "寻找青铜钥匙"}},
                {"name": "陆沉", "role": "反派", "gender": "男", "age": "35", "identity": "陆家商队后人",
                 "appearance": "衣着考究，手指修长，总戴一副黑手套", "personality": "表面温和，内里多疑狠辣", "motivation": "夺回商队名单并抹去陆家的黑历史",
                 "speech_style": "慢条斯理，喜欢用敬语和反问施压", "abilities": "财力雄厚、人脉广", "flaws": "自负，轻视小人物",
                 "growth_arc": "由暗处走向台前，最终被自己的布局反噬", "importance": 9, "initial_state": {"location": "青石镇外宅院", "condition": "正常", "goal": "追查名单下落"}},
                {"name": "老周", "role": "导师", "gender": "男", "age": "61", "identity": "旧书铺掌柜",
                 "appearance": "身形微驼，戴老花镜，手上总有墨迹", "personality": "谨慎、念旧、护短", "motivation": "守住老友留下的秘密",
                 "speech_style": "慢条斯理，爱讲旧事，训人时常用“你听我说”开头", "abilities": "熟悉青石镇掌故与旧商队暗记", "flaws": "年纪大、腿脚不便，过于保守",
                 "growth_arc": "从隐瞒真相到交出全部线索", "importance": 7, "initial_state": {"location": "青石镇旧书铺", "condition": "正常", "goal": "保护林砚"}},
            ],
            "relations": [
                {"from": "林砚", "to": "老周", "relation": "师徒", "description": "老周收留林砚并教他整理旧档案"},
                {"from": "苏晚", "to": "林砚", "relation": "合作者", "description": "因青铜钥匙结识，互相试探后结成同盟"},
                {"from": "陆沉", "to": "林砚", "relation": "对手", "description": "陆沉认为名单在旧书铺，双方争夺线索"},
            ],
        }
    if marker == "chapter_plan":
        m = re.search(r"从第\s*(\d+)\s*章开始，连续生成\s*(\d+)\s*章", user)
        if m:
            n, cnt = int(m.group(1)), int(m.group(2))
        else:
            n, cnt = _chapter_number(user), 4
        plans = []
        for k in range(n, n + max(1, cnt)):
            plans.append({
                "chapter_number": k, "title": f"第{k}章 旧井灯火",
                "goal": f"推进第{k}章的主线线索，揭示旧井暗道的一部分真相",
                "summary": f"苏晚与老周根据地图和线索前往旧井，与神秘送信人周旋，拿到名单的残页。",
                "scenes": [
                    {"index": 1, "location": "旧书铺", "characters": ["苏晚", "老周"], "purpose": "发现地图与纸条", "conflict": "是否赴约", "outcome": "决定前往旧井"},
                    {"index": 2, "location": "祠堂", "characters": ["苏晚", "老周"], "purpose": "找到水道图", "conflict": "地图真假难辨", "outcome": "带走薄册子"},
                    {"index": 3, "location": "旧井", "characters": ["苏晚", "老周"], "purpose": "与送信人接触", "conflict": "对方身份不明", "outcome": "得到名单残页"},
                ],
                "key_events": [f"第{k}章线索推进：旧井旁出现神秘送信人"], "character_focus": ["苏晚", "老周"],
                "foreshadow_actions": [{"action": "plant" if k == 1 else "advance", "title": "青铜钥匙的来历", "description": "钥匙与旧码头暗渠有关"}],
                "ending_hook": "送信人留下名单残页，并点出名单上有一个熟悉的名字。",
            })
        return {"plans": plans}
    if marker == "scene_plan":
        return {"scenes": [
            {"index": 1, "title": "地图与纸条", "location": "旧书铺", "time": "清晨", "characters": ["苏晚", "老周"], "pov": "苏晚", "purpose": "引出任务", "conflict": "是否赴约", "turning_point": "纸条背面的暗记", "outcome": "决定先查铁匠铺"},
            {"index": 2, "title": "祠堂偏门", "location": "祠堂", "time": "上午", "characters": ["苏晚", "老周"], "pov": "苏晚", "purpose": "获取新线索", "conflict": "真假地图", "turning_point": "找到水道图与名单帛书", "outcome": "确认内部有人泄密"},
            {"index": 3, "title": "旧井之约", "location": "旧井", "time": "雨夜", "characters": ["苏晚", "老周"], "pov": "苏晚", "purpose": "推进主线冲突", "conflict": "送信人身份不明", "turning_point": "对方留下名单残页", "outcome": "得到下一步线索"}]}
    if marker in ("chapter_draft", "revise_chapter", "polish_chapter"):
        # 正文/返工为纯文本：首行「标题：...」+ 正文；续写请求只返回续写段落
        if "续写" in user and "已写正文结尾" in user:
            return _gen_content(900 + STATE.counts.get(marker, 0), salt=7)
        queue = STATE.draft_queue if marker == "chapter_draft" else STATE.revise_queue
        content = queue.pop(0) if queue else clean_content(ch)
        return f"标题：第{ch}章 旧井灯火\n\n{content}"
    if marker == "quality_review":
        if STATE.quality_queue:
            return STATE.quality_queue.pop(0)
        if "矛盾测试" in user:
            return {"scores": _scores(70), "issues": [
                {"type": "时间线矛盾", "severity": "major", "evidence": "墙上的更漏明明写着第9天，可镇上的人都说今天是第1天",
                 "location": "结尾段", "suggestion": "统一时间线，明确当前是第几天"},
                {"type": "剧情逻辑", "severity": "major", "evidence": "林砚笑道：“矛盾测试，我这就去把井盖掀开。”",
                 "location": "倒数第二段", "suggestion": "人物当前状态不允许其行动，需修改"}], "summary": "存在明显时间线与人物状态矛盾"}
        return {"scores": _scores(92), "issues": [], "summary": "情节推进清晰，人物语言有区分度，场景细节充分，与前文衔接自然。"}
    if marker == "originality_review":
        if STATE.originality_queue:
            return STATE.originality_queue.pop(0)
        if "抄袭测试" in user:
            return {"risk_level": "高", "similarities": [{"source": "未知来源文本", "evidence": "高度相似的段落", "similarity": "高"}],
                    "issues": [{"type": "疑似过度借鉴", "severity": "major", "evidence": "与已知文本存在大段相似表达", "suggestion": "重写该段落"}], "summary": "存在较高相似风险"}
        return {"risk_level": "低", "similarities": [], "issues": [], "summary": "未发现与项目内章节或跨项目章节的明显相似内容；本结果仅为风险提示，不构成绝对原创证明。"}
    if marker == "compliance_review":
        if STATE.compliance_queue:
            return STATE.compliance_queue.pop(0)
        if "违禁词测试" in user:
            return {"passed": False, "risk_level": "高", "violations": [
                {"category": "平台内容要求", "severity": "critical", "evidence": "正文中出现违禁词测试内容", "reason": "涉及平台禁止的高风险内容描写", "suggestion": "删除相关情节或改写"}],
                "summary": "存在高风险违规内容，一票否决"}
        return {"passed": True, "risk_level": "无", "violations": [], "summary": "未发现违反法律法规、平台内容要求、未成年人保护及侵权风险的内容。"}
    if marker == "memory_extract":
        if STATE.memory_queue:
            return STATE.memory_queue.pop(0)
        if ch <= 1:
            changes = [{"character": "林砚", "field": "condition", "from": "正常", "to": "重伤", "reason": "在旧井旁遭遇伏击，左臂重伤"},
                       {"character": "林砚", "field": "location", "from": "青石镇旧书铺", "to": "青石镇旧井", "reason": "前往旧井赴约"}]
            foresee = [{"title": "青铜钥匙的来历", "action": "plant", "description": "青铜钥匙与三十年前商队有关"}]
            facts = ["第1天：苏晚与老周在旧书铺发现指向旧井的纸条。", "第1天：青铜钥匙与三十年前商队有关。"]
        else:
            changes = [{"character": "林砚", "field": "condition", "from": "重伤", "to": "重伤", "reason": "伤势尚未痊愈"},
                       {"character": "林砚", "field": "knowledge", "from": "", "to": "青铜钥匙能打开旧井暗渠", "reason": "从名单残页得知"}]
            foresee = [{"title": "青铜钥匙的来历", "action": "advance", "description": f"第{ch}章进一步确认钥匙与旧井暗渠的关系"}]
            facts = [f"第{ch}天：苏晚与老周在旧井旁获得名单残页。", f"第{ch}天：青铜钥匙能打开旧井暗渠。"]
        return {
            "summary": f"第{ch}章：苏晚与老周追查青铜钥匙线索，林砚在旧井事件中重伤，名单残页指向商会内部。",
            "characters_appearing": ["苏晚", "老周", "林砚"],
            "events": [{"event": f"第{ch}章：旧井旁出现神秘送信人并留下名单残页", "event_type": "主线", "characters": ["苏晚", "老周"]},
                       {"event": f"第{ch}章：林砚在旧井事件中重伤", "event_type": "人物", "characters": ["林砚"]}],
            "character_changes": changes,
            "timeline": [{"time_marker": f"第{ch}天", "event": f"第{ch}章旧井之约"}],
            "foreshadow_changes": foresee,
            "facts": facts,
            "unresolved_conflicts": ["名单上被划去的三个名字是谁", "送信人的真实身份"],
        }
    if marker == "publishing_meta":
        return {"title": "青铜密钥", "description": "一封来自未来的信，一把打不开的青铜钥匙，青石镇的旧井之下埋着三十年前商队失踪的全部真相。苏晚与老周循着地图与名单残页，一步步走近被刻意掩埋的历史。",
                "tags": ["悬疑", "脑洞", "民俗", "推理"], "checklist": {"title_ok": True, "description_ok": True, "tags_ok": True},
                "notes": "标题简洁有钩子，简介突出核心悬念"}
    if marker == "ops_advice":
        return {"summary": "数据不足时无法判断读者留存，仅基于已导入数据与成本给出建议。",
                "findings": [{"metric": "成本", "observation": "模型调用成本主要来自章节创作与审查", "evidence": "见成本汇总"}],
                "suggestions": [{"area": "成本", "advice": "为主笔与审查任务分别分配性价比合适的模型", "reason": "不同任务对模型能力要求不同", "priority": "中"}]}
    return {"ok": True}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = body.get("model", "")
    messages = body.get("messages") or []
    system = "\n".join(m.get("content", "") for m in messages if m.get("role") == "system")
    user = "\n".join(m.get("content", "") for m in messages if m.get("role") != "system" and m.get("content"))
    marker = _marker(system)
    STATE.prompts.append({"marker": marker, "model": model, "system": system, "user": user})
    STATE.bodies.append(body)
    if model in STATE.delay_models:
        await asyncio.sleep(STATE.delay_models[model])
    if model in STATE.large_models:
        return _json_resp("x" * (17 * 1024 * 1024), 10, 10)
    if model in STATE.reject_thinking_models and "thinking" in body:
        return JSONResponse(status_code=400, content={"error": {"message": "unknown parameter: thinking"}})
    if model in STATE.reject_reasoning_effort_models and "reasoning_effort" in body:
        return JSONResponse(status_code=400, content={"error": {"message": "unknown parameter: reasoning_effort"}})
    if model in STATE.empty_models:
        return JSONResponse({
            "id": "mock-empty", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 123, "completion_tokens": 456, "total_tokens": 579}})
    STATE.counts[marker] = STATE.counts.get(marker, 0) + 1

    if model in STATE.fail_models:
        return JSONResponse(status_code=STATE.fail_models[model], content={"error": {"message": f"mock failure for {model}"}})

    prompt_tokens = max(10, len(system) // 2 + len(user) // 2)
    if body.get("stream"):
        chunk = json.dumps({"id": "mock", "choices": [{"delta": {"content": "1 2 3"}, "index": 0}]}, ensure_ascii=False)
        return PlainTextResponse(f"data: {chunk}\n\ndata: [DONE]\n\n", media_type="text/event-stream")

    # 能力探测请求
    if body.get("tools"):
        content = json.dumps({"tool_calls": [{"id": "call_ping", "type": "function",
                                              "function": {"name": "ping", "arguments": "{\"x\": \"1\"}"}}]})
        if body.get("tool_choice") == "auto" and "必须调用" not in user and "ping" not in user:
            pass
        return JSONResponse({"id": "mock-tool", "object": "chat.completion", "model": model,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [
                                 {"id": "call_ping", "type": "function", "function": {"name": "ping", "arguments": "{\"x\": \"1\"}"}}]},
                                 "finish_reason": "tool_calls"}],
                             "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28}})
    if marker == "unknown" and "只回复" in user:
        return _json_resp("OK", 12, 2)
    if marker == "unknown" and body.get("response_format"):
        return _json_resp('{"ok": true}', 15, 5)

    answer = _build_answer(marker, user, system)
    content = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    completion_tokens = max(10, len(content) // 2)
    finish = STATE.finish_reason_queue.pop(0) if STATE.finish_reason_queue else "stop"
    return _json_resp(content, prompt_tokens, completion_tokens, finish_reason=finish)


@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": [{"id": "mock-primary"}, {"id": "mock-backup"}]}


@app.post("/reset")
async def reset():
    STATE.reset()
    return {"ok": True}


# ---- 用于市场研究「合规公开页面采集」测试的模拟站点 ----
@app.get("/robots.txt")
async def robots():
    return PlainTextResponse("User-agent: *\nDisallow: /private/\nAllow: /\n")


@app.get("/public/page")
async def public_page():
    return PlainTextResponse(
        "<html><head><title>公开榜单页</title></head><body><h1>番茄公开榜单</h1>"
        "<p>本页面为公开可访问的榜单信息，仅用于测试 robots.txt 合规采集。</p></body></html>",
        media_type="text/html; charset=utf-8")


@app.get("/private/page")
async def private_page():
    return PlainTextResponse("<html><body>登录后可见</body></html>", media_type="text/html; charset=utf-8")
