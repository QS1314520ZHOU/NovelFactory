"""签约整改第二批：AI味最重定向润色入口/标题口语化/源头防同构验收。"""
import inspect
from collections import Counter
from pathlib import Path

from app import agents, platform_precheck
from app.agents import CHAPTER_TITLE_RULES, _writer_rules, structure_rotation

ROOT = Path(__file__).resolve().parents[2]


def test_new_book_rotation_acceptance_83_chapters():
    """新书源头防同构验收：83 章轮换相邻不同构、分布均衡。"""
    rows = [structure_rotation(i) for i in range(1, 84)]
    names = [r["name"] for r in rows]
    assert all(a != b for a, b in zip(names, names[1:]))
    counts = Counter(names)
    assert len(counts) == 8
    assert min(counts.values()) >= 8, counts
    for i, r in enumerate(rows):
        assert r["chapter_number"] == i + 1
        assert r["name"] in r["instruction"]
        if i:
            assert r["previous_name"] == names[i - 1]


def test_rotation_injected_into_generation_prompts():
    """生成侧实测落点：场景计划与主笔提示词都注入轮换指令。"""
    assert "structure_rotation" in inspect.getsource(
        agents.scene_plan_agent)
    assert "structure_rotation" in inspect.getsource(agents.writer_agent)


def test_chapter_title_colloquial_rules():
    assert "口语化" in CHAPTER_TITLE_RULES
    assert "财务" in CHAPTER_TITLE_RULES
    assert "审计" in CHAPTER_TITLE_RULES
    # 主笔与剧情规划都带标题规则，后续章节标题不再术语堆砌
    assert CHAPTER_TITLE_RULES in _writer_rules(2000, 6000)
    assert "CHAPTER_TITLE_RULES" in inspect.getsource(agents.plot_agent)


def _ch(num, text):
    return {"_id": f"ch{num}", "chapter_number": num,
            "title": f"第{num}章", "content": text, "status": "ARCHIVED"}


def test_worst_chapters_carry_chapter_id_for_targeted_polish():
    cliche = ("他不禁心中一震，嘴角微微上扬，眼中闪过一丝寒意。"
              "就在这时，话音刚落，他深吸一口气，缓缓开口，"
              "淡淡地说道：仿佛命运的齿轮开始转动。") * 6
    clean = ("林知遥把账本往桌上一拍：这笔钱谁花的？\n\n"
             "老周缩了缩脖子，没敢吭声。\n\n"
             "三百灵石，够外门吃半个月了。她把算盘推过去，"
             "你自己算，算不清今晚别睡。") * 3
    chapters = [_ch(1, clean), _ch(2, cliche), _ch(3, clean)]
    readiness = platform_precheck.signing_readiness(
        chapters, signing_mode="semi_serial")
    worst = readiness["worst_chapters"]
    assert worst and worst[0]["chapter_number"] == 2
    assert worst[0]["chapter_id"] == "ch2"
    assert all(w["chapter_id"] for w in worst)
    risks = [w["risk_score"] for w in worst]
    assert risks == sorted(risks, reverse=True)


def test_worst_polish_ui_entry():
    vue = (ROOT / "frontend/src/views/Publishing.vue").read_text(
        encoding="utf-8")
    for needle in ("定向润色这", "startWorstPolish", "chapter_ids",
                   "AI味最重"):
        assert needle in vue, needle
