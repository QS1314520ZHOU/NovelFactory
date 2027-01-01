"""第二轮复核规格回归：选优严格化 + 全书诊断A-H + 开篇不强制。

不改真实正文、不推送；合成文本验证判定逻辑。
"""
from app import detemplate, platform_precheck

CLICHE = ("清晨，他不禁心中一震，嘴角微微上扬，眼中闪过一丝精光。"
          "就在这时，她缓缓开口，淡淡地说道：“账目不对。”"
          "他深吸一口气，不由得点了点头。与此同时，空气仿佛凝固，"
          "全场寂静，鸦雀无声。话音刚落，众人心中一惊，瞳孔一缩。") * 26
CLEAN = ("账房门被踹开时，林知遥正把欠条按在算盘上。"
         "“三天。”她说，“少一文，你就自己去跟掌门解释。”"
         "谷满囤捏着袖口，半天挤出一句：“库里真没银子了。”"
         "她抽出上月流水，指尖停在第三行：“那这笔二百两的修缮费，"
         "修的是哪面墙？”窗外有人咳了一声，脚步声停在门边没进来。"
         "林知遥把账本合上，声音压低：“今晚把原始票据送来，"
         "我只认票，不认嘴。”") * 14
DIAG = [{"category": "套话堆叠", "evidence": "他不禁心中一震，嘴角微微上扬",
         "interpretation": "套话密度高"}]
BASE = {"quality_total": 80, "originality_risk": "低",
        "compliance_passed": True, "critical_count": 0, "major_count": 0,
        "issues": []}


def resolved_entry(category, before_evidence="他不禁心中一震，嘴角微微上扬",
                   after_evidence="账房门被踹开时，林知遥正把欠条按在算盘上",
                   status="semantically_resolved", confidence=0.9):
    """逐问题复审协议条目（第四轮：纯字符串名单不再算语义解决）。"""
    return {"category": category, "status": status,
            "before_evidence": before_evidence,
            "after_evidence": after_evidence,
            "reasoning": "原稿套话句已改为具体场景动作，问题语义消失",
            "confidence": confidence}


def _ch(i, content=CLICHE):
    return {"_id": f"c{i}", "chapter_number": i, "title": f"第{i}章",
            "content": content, "status": "ARCHIVED", "version_count": 1}


def test_no_diagnosis_no_forced_rewrite():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 99},
                                 50, 0, diagnosis=[],
                                 before_text=CLEAN, after_text=CLEAN + "新")
    assert not d["accept"] and "不为分数强行重写" in d["reasons"][0]


def test_unresolved_problem_keeps_original():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 95},
                                 60, 58, diagnosis=DIAG,
                                 before_text=CLICHE,
                                 after_text=CLICHE.replace("清晨", "傍晚"))
    assert not d["accept"] and d["unresolved_categories"]


def test_score_unchanged_no_substantive_improvement():
    d = detemplate.choose_better(BASE, dict(BASE), 30, 30,
                                 diagnosis=DIAG, before_text=CLICHE,
                                 after_text=CLICHE.replace("清晨", "傍晚"))
    assert not d["accept"] and not d["substantive_improvement"]


def test_score_decline_keeps_original():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 70},
                                 20, 10, diagnosis=DIAG,
                                 before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"]


def test_new_major_rejected_even_if_score_up():
    after = {**BASE, "quality_total": 99, "major_count": 1}
    d = detemplate.choose_better(BASE, after, 60, 5, diagnosis=DIAG,
                                 before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"] and any("major" in r for r in d["reasons"])


def test_new_critical_and_compliance_rejected():
    after = {**BASE, "quality_total": 99, "critical_count": 1,
             "compliance_passed": False}
    d = detemplate.choose_better(BASE, after, 60, 5, diagnosis=DIAG,
                                 before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"] and len(d["reasons"]) >= 2


def test_resolved_and_improved_accepted():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 88},
                                 60, 10, diagnosis=DIAG,
                                 before_text=CLICHE, after_text=CLEAN)
    # 第四轮：major 仅信号消失进待复审，不正式采用、不覆盖原稿
    assert not d["accept"] and d["pending_semantic_review"]
    assert d["adoption_status"] == "pending_semantic_review"
    assert d["resolved_categories"] == []
    assert d["signal_removed_categories"] == ["套话堆叠"]
    assert not d["substantive_improvement"]
    # 逐问题复审按协议判语义解决后才正式采用
    after = {**BASE, "quality_total": 88,
             "resolved_diagnoses": [resolved_entry("套话堆叠")]}
    d2 = detemplate.choose_better(BASE, after, 60, 10, diagnosis=DIAG,
                                  before_text=CLICHE, after_text=CLEAN)
    assert d2["accept"] and d2["resolved_categories"] == ["套话堆叠"]
    assert d2["substantive_improvement"]


def test_untargeted_rewrite_rejected():
    # 证据句原样保留，只在别处改字：未针对诊断
    after_text = CLICHE + "他走出门外，看了看天色，又回屋坐下喝茶。"
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 95},
                                 60, 20, diagnosis=DIAG,
                                 before_text=CLICHE, after_text=after_text)
    assert not d["accept"]


def test_grade_not_improved_when_unresolved():
    effect = {"before_composite": 50, "after_composite": 60,
              "diagnosed_categories": ["套话堆叠"],
              "resolved_categories": [], "decision": "accept"}
    g = detemplate.grade_polish_effect(60, 10, effect)
    assert g["effect_grade"] == "unchanged"
    assert not g["export_recommended"]


def test_book_diagnosis_a_to_h_with_evidence():
    chapters = [_ch(i, CLICHE if i % 2 else CLEAN) for i in range(1, 9)]
    diag = platform_precheck.book_quality_diagnosis(
        chapters, signing_mode="semi_serial")
    keys = [i["key"] for i in diag["items"]]
    assert len(keys) == 8 and keys[0].startswith("A_") \
        and keys[-1].startswith("H_")
    for item in diag["items"]:
        assert item["grade"] and item["evidence"] and item["impact"]
        assert item["suggestion"] and item["auto_fixable"]
        assert item["manual_needed"]
    assert diag["samples"]["first3"] == [1, 2, 3]
    assert diag["samples"]["ending"] == [6, 7, 8]
    assert diag["samples"]["ai_flavor_worst"]
    assert diag["samples"]["synopsis_worst"]


def test_external_originality_unverifiable_not_internal_green():
    diag = platform_precheck.book_quality_diagnosis([_ch(1, CLEAN)])
    assert diag["external_originality"]["status"] == "无法验证"
    assert "不等于外部原创性" in diag["external_originality"]["note"]
    assert "AI味" in diag["ai_flavor_note"]
    readiness = platform_precheck.signing_readiness(
        [_ch(i, CLEAN) for i in range(1, 4)], signing_mode="semi_serial")
    assert readiness["book_diagnosis"]["items"]
    assert readiness["reference_only"] is True
    assert "不承诺过审" in readiness["disclaimer"]


def test_opening_single_chapter_signal_not_forced():
    # 前三章只有一章冲突弱/章末平收：不进强制诊断分类
    chapters = [_ch(1, CLEAN), _ch(2, CLEAN),
                _ch(3, "他坐在窗边喝茶，看云慢慢飘过屋檐，想起小时候的事，"
                       "心里很平静，什么也不想做，就这样坐了很久很久。" * 30)]
    diag = detemplate.diagnose_chapters(chapters, opening_focus=True)
    cats3 = [c["category"] for c in diag["c3"]["categories"]]
    assert not any("冲突密度" in c or "章末钩子" in c for c in cats3)
