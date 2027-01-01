"""第三轮专项复核回归：选优四状态 + A-H来源局限 + 签约规则隔离。

不改真实正文、不推送；合成文本验证判定逻辑。
"""
from app import detemplate, platform_precheck, short_story
from tests.test_review_round2 import (BASE, CLEAN, CLICHE, _ch,
                                      resolved_entry)

DIAG2 = [
    {"category": "套话堆叠", "severity": "major",
     "evidence": "他不禁心中一震，嘴角微微上扬", "interpretation": "套话"},
    {"category": "梗概式推进", "severity": "major",
     "evidence": "清晨，他不禁心中一震", "interpretation": "梗概"},
]
SYNOPSIS = ("随后他去了账房，接着他查了流水，于是他决定上报。"
            "随后她去了库房，接着她点了银子，于是她决定封存。") * 30


def test_multi_problem_only_one_addressed_rejected():
    # 套话信号消失，但梗概式仍在：只解决一个不采用、不标改善
    after_text = CLEAN + SYNOPSIS
    d = detemplate.choose_better(
        BASE, {**BASE, "quality_total": 99}, 60, 5, diagnosis=DIAG2,
        before_text=CLICHE, after_text=after_text)
    states = {s["category"]: s["status"] for s in d["problem_states"]}
    assert states["梗概式推进"] == "unresolved"
    assert not d["accept"] and not d["substantive_improvement"]
    eff = {"before_composite": 50, "after_composite": 90,
           "decision": "accept", "problem_states": d["problem_states"]}
    assert detemplate.grade_polish_effect(
        60, 5, eff)["effect_grade"] == "unchanged"


def test_all_problems_signal_removed_accepted_not_semantic():
    # 第四轮改判：major 全信号消失也只进待复审，不正式采用
    d = detemplate.choose_better(
        BASE, {**BASE, "quality_total": 82}, 60, 10, diagnosis=DIAG2,
        before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"] and d["pending_semantic_review"]
    # 信号消失≠语义解决：resolved 必须为空
    assert d["resolved_categories"] == []
    assert set(d["signal_removed_categories"]) == {"套话堆叠", "梗概式推进"}
    assert all(s["status"] == "signal_removed"
               for s in d["problem_states"])


def test_semantically_resolved_requires_explicit_verification():
    after = {**BASE, "quality_total": 82,
             "resolved_diagnoses": [resolved_entry("套话堆叠"),
                                    resolved_entry("梗概式推进")]}
    d = detemplate.choose_better(BASE, after, 60, 10, diagnosis=DIAG2,
                                 before_text=CLICHE, after_text=CLEAN)
    assert d["accept"]
    assert set(d["resolved_categories"]) == {"套话堆叠", "梗概式推进"}


def test_partial_unverified_major_rejected_not_resolved():
    diag = DIAG2 + [{"category": "结构骨架同构", "severity": "major",
                     "evidence": "清晨，他不禁心中一震",
                     "interpretation": "同构"}]
    d = detemplate.choose_better(
        BASE, {**BASE, "quality_total": 99}, 60, 5, diagnosis=diag,
        before_text=CLICHE, after_text=CLEAN)
    states = {s["category"]: s["status"] for s in d["problem_states"]}
    assert states["结构骨架同构"] == "unverified"
    assert "结构骨架同构" not in d["resolved_categories"]
    assert not d["accept"] and not d["substantive_improvement"]


def test_critical_signal_removed_only_rejected():
    diag = [{"category": "套话堆叠", "severity": "critical",
             "evidence": "他不禁心中一震，嘴角微微上扬",
             "interpretation": "套话"}]
    d = detemplate.choose_better(
        BASE, {**BASE, "quality_total": 99}, 60, 5, diagnosis=diag,
        before_text=CLICHE, after_text=CLEAN)
    assert d["problem_states"][0]["status"] == "signal_removed"
    assert not d["accept"]  # critical 须全部语义解决
    after = {**BASE, "quality_total": 82,
             "resolved_diagnoses": [resolved_entry("套话堆叠")]}
    d2 = detemplate.choose_better(BASE, after, 60, 10, diagnosis=diag,
                                  before_text=CLICHE, after_text=CLEAN)
    assert d2["accept"] and d2["resolved_categories"] == ["套话堆叠"]


def test_new_causal_major_rejected_even_same_count():
    before = {**BASE, "major_count": 1,
              "issues": [{"type": "套话", "severity": "major",
                          "evidence": "x"}]}
    after = {**BASE, "quality_total": 99, "major_count": 1,
             "issues": [{"type": "人物前后矛盾", "severity": "major",
                         "evidence": "他昨日已死今日出场"}]}
    d = detemplate.choose_better(before, after, 60, 10, diagnosis=DIAG2,
                                 before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"]
    assert any("因果/人物" in r for r in d["reasons"])


def test_score_rise_alone_not_accepted():
    # 综合分大涨但问题未解决：不凭综合分采用
    d = detemplate.choose_better(
        BASE, {**BASE, "quality_total": 100}, 60, 58, diagnosis=DIAG2,
        before_text=CLICHE,
        after_text=CLICHE.replace("清晨", "傍晚"))
    assert not d["accept"] and d["composite_delta"] > 0


def test_book_diagnosis_meta_and_insufficient():
    chapters = [_ch(i, CLEAN) for i in range(1, 9)]
    diag = platform_precheck.book_quality_diagnosis(
        chapters, signing_mode="semi_serial")
    for item in diag["items"]:
        assert item["data_source"] and item["method"]
        assert item["limitations"] and "evidence_chapters" in item
        assert isinstance(item["needs_model"], bool)
        assert isinstance(item["needs_human"], bool)
        assert item["sufficiency"]
    by_key = {i["key"]: i for i in diag["items"]}
    # 无人物名单 B 无法充分判断；H 代理恒无法充分判断；
    # 半连载 G 不查整本闭环，无法充分判断
    assert by_key["B_characters"]["grade"] == "无法充分判断"
    assert by_key["H_logic"]["grade"] == "无法充分判断"
    assert by_key["G_closure"]["grade"] == "无法充分判断"
    diag2 = platform_precheck.book_quality_diagnosis(
        chapters, signing_mode="complete", is_finished=True,
        characters=["林知遥"])
    by2 = {i["key"]: i for i in diag2["items"]}
    assert by2["B_characters"]["sufficient"] is True
    assert by2["G_closure"]["sufficient"] is True


def test_signing_rules_isolated():
    rules = platform_precheck.SIGNING_RULES
    assert set(rules) == {"serial", "semi_serial", "complete",
                          "short_story"}
    assert rules["semi_serial"]["word_threshold"] == 300000
    assert rules["serial"]["word_nodes"] == [20000, 50000, 80000]
    assert rules["complete"]["completeness_check"] is True
    assert rules["semi_serial"]["completeness_check"] is False
    assert "待" in rules["short_story"]["source_status"]
    assert rules["short_story"]["tier_ranges"]["ultra_short"] == [8000, 24900]
    # 短故事档位读独立配置，与长篇门槛无关
    assert short_story.TIER_RANGES["ultra_short"] == (8000, 24900)
    assert short_story.SIGNING_MIN_WORDS == 6000
    assert short_story.word_tier(12000)["tier"] == "ultra_short"
    assert short_story.word_tier(24950)["tier"] == "between_tiers"


def test_unknown_mode_no_long_threshold_applied():
    chapters = [_ch(i, CLEAN) for i in range(1, 5)]
    for mode in ("unknown", "short_story", ""):
        r = platform_precheck.signing_readiness(chapters,
                                                signing_mode=mode)
        keys = [b["key"] for b in r["score_breakdown"]]
        assert "completeness" not in keys and "water" not in keys
        assert "signing_mode_unknown" in keys
    r = platform_precheck.signing_readiness(chapters,
                                            signing_mode="complete")
    assert "completeness" in [b["key"] for b in r["score_breakdown"]]
    r = platform_precheck.signing_readiness(chapters,
                                            signing_mode="semi_serial")
    assert "water" in [b["key"] for b in r["score_breakdown"]]
