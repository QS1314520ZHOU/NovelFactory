"""平台预检回归：签约/投稿被拒后的 AI 味与开篇检测。"""
from pathlib import Path

from app import platform_precheck as pp
from app.checks import quality_heuristics
from app.publishing import precheck_conclusion, precheck_report_markdown
from app.short_story import build_submission_package

CLICHE = ("他不禁心中一震，嘴角微微上扬，眼中闪过一丝精光。就在这时，"
          "她缓缓开口，淡淡地说道：“你来了。”他深吸一口气，不由得点了点头。"
          "与此同时，空气仿佛凝固，全场寂静，鸦雀无声。话音刚落，"
          "众人心中一惊，瞳孔一缩，眉头一皱。") * 12

NATURAL = ("账房的算盘珠子卡住了。林小满用指甲抠了两下，没抠动，干脆把"
           "整个算盘倒过来抖。哗啦一声，三枚铜钱滚到门槛边。“又少了？”"
           "老周蹲在门口啃烧饼，芝麻掉了一地。“少三文。”“那就记我账上。”"
           "老周把烧饼掰一半递过来，“反正你那账本，掌柜的从来不看。”"
           "林小满没接。她盯着门槛外那串湿脚印——昨晚没下雨。") * 6


def test_cliche_text_high_risk():
    r = pp.analyze_ai_flavor(CLICHE)
    assert r["risk_score"] >= 60 and r["level"] == "red"
    assert r["cliche_density_per_1000"] >= 5
    assert r["evidence"]


def test_natural_text_not_red():
    r = pp.analyze_ai_flavor(NATURAL)
    assert r["level"] != "red", r


def test_quality_heuristics_flags_template_major():
    h = quality_heuristics(CLICHE, word_count_min=100)
    assert any(i["type"] == "模板化表达" and i["severity"] == "major"
               for i in h["issues"])


def test_opening_no_hook_red_fixes():
    calm = "这是一个大陆。境界分为九等，宗门林立，家族势力盘根错节。" * 30
    chapters = [{"chapter_number": i, "content": calm} for i in (1, 2, 3)]
    r = pp.opening_check(chapters)
    assert r["level"] == "red" and r["fixes"]


def test_structure_similarity_detects_same_openings():
    chapters = [{"chapter_number": i,
                 "content": f"清晨的阳光洒进院子。他起床了。今天要去集市{i}。\n\n夜幕降临，他睡了。"}
                for i in range(1, 6)]
    r = pp.structure_similarity(chapters)
    assert r["opening_duplicates"] and r["duplicate_ratio"] > 0


def test_signing_readiness_red_advice_not_waste():
    chapters = [{"chapter_number": i, "content": CLICHE} for i in (1, 2, 3)]
    r = pp.signing_readiness(chapters, duplicate_titles=1)
    assert r["level"] == "red"
    assert "浪费" in r["advice"] and "不承诺过审" in r["disclaimer"]
    assert r["fixes"] and r["fixes"][0]["priority"] == 1


def test_signing_readiness_empty_red():
    r = pp.signing_readiness([])
    assert r["level"] == "red" and r["score"] == 0


def test_short_story_package_has_platform_precheck():
    pkg = build_submission_package(
        {"_id": "s1", "title": "测试", "status": "ready",
         "target_tier": "ultra_short", "target_words": 12000,
         "content": CLICHE}, CLICHE)
    # 第三轮规则隔离：短故事不套长篇完结扣分，套话稿为黄灯非绿
    assert pkg["platform_precheck"]["level"] != "green"
    assert pkg["platform_precheck"]["signing_mode"] == "short_story"
    assert any(c["key"] == "platform_precheck" and not c["passed"]
               for c in pkg["checklist"])
    assert any("平台预检非绿灯" in w for w in pkg["warnings"])


def test_structure_fingerprint_same_skeleton():
    chapters = [{"chapter_number": i,
                 "content": "他查账，拿出证据对质，揭穿对方，账目一笔笔算清。"}
                for i in range(1, 8)]
    r = pp.structure_fingerprint(chapters)
    assert r["same_structure_ratio"] >= 0.4 and r["evidence"]
    readiness = pp.signing_readiness(chapters)
    assert any(f["kind"] == "same_structure" for f in readiness["fixes"])


def test_precheck_conclusion_non_green_never_says_passed():
    """2026-12-31 实证：硬伤全绿但就绪度黄灯，标题显「预检通过」误导作者。"""
    yellow = precheck_conclusion(
        True, {"level": "yellow", "score": 62, "label": "改完再申请"})
    assert yellow["level"] == "yellow" and not yellow["all_passed"]
    assert "硬伤检查通过，但签约就绪度黄灯（62分" in yellow["title"]
    assert not yellow["title"].startswith("预检通过")
    red = precheck_conclusion(
        True, {"level": "red", "score": 30, "label": "未就绪，别申请"})
    assert red["level"] == "red" and not red["all_passed"]
    assert "硬伤检查通过，但签约就绪度红灯（30分" in red["title"]
    green = precheck_conclusion(
        True, {"level": "green", "score": 88, "label": "可尝试申请"})
    assert green["all_passed"] and "非官方评分" in green["title"] and "不保证过审" in green["title"]
    hard_fail = precheck_conclusion(
        False, {"level": "green", "score": 88, "label": "可尝试申请"})
    assert not hard_fail["all_passed"]
    assert hard_fail["title"].startswith("预检未通过")


def test_precheck_report_conclusion_and_readiness_first():
    report = {
        "chapter_count": 3, "hard_passed": True, "all_passed": False,
        "signing_readiness": {"level": "yellow", "score": 62,
                              "label": "改完再申请", "advice": "改完再申请",
                              "disclaimer": "不承诺过审", "fixes": []},
        "items": [{"key": "signing_readiness", "label": "签约就绪度（平台预检）",
                   "ok": False, "level": "warning", "detail": "黄灯"},
                  {"key": "duplicate_titles", "label": "章节标题全书唯一",
                   "ok": True, "level": "ok", "detail": "无重复标题"}],
        "repair_suggestions": []}
    md = precheck_report_markdown(report, "测试书")
    assert "硬伤检查通过，但签约就绪度黄灯" in md
    assert "预检结论：通过" not in md
    assert md.index("签约就绪度（文本风险指标，非官方评分）") < md.index("预检清单")


def test_publishing_precheck_ui_not_misleading():
    """前端静态回归：就绪度大卡常驻、指标卡、证据折叠、无误导标题。"""
    vue = (Path(__file__).resolve().parents[2]
           / "frontend/src/views/Publishing.vue").read_text(encoding="utf-8")
    assert "precheck.all_passed ? '预检通过'" not in vue
    assert "硬伤检查通过，但签约就绪度黄灯" in vue
    assert "硬伤检查通过，但签约就绪度红灯" in vue
    # 2026-12-31 UI重做：就绪度大卡+分数环+指标小卡+修改卡片折叠证据
    assert "readiness-hero" in vue and "score-ring" in vue
    assert "metric-grid" in vue and "readinessMetrics" in vue
    assert "fix-card" in vue and "evidence-fold" in vue
    assert "check-grid" in vue and "hardCheckItems" in vue
    # 预检清单/修改清单不再限高藏行
    precheck_section = vue.split('name="precheck"')[1].split('name="records"')[0]
    assert 'max-height="420"' not in precheck_section
    assert 'max-height="320"' not in precheck_section


_SAME = ("账目不清，她决定查账。\n\n她核对账目，搜集证据。\n\n"
         "她拿证据对质，证据确凿，对方当场认罪。")
_VARIED_TEMPLATES = [
    _SAME,
    "欠账的人堵门，她开出条件谈判。\n\n讨价还价半天，对方让步。\n\n各退一步，答应赔偿。",
    "食堂入不敷出，她去采买备货。\n\n招呼客人，盘点库存。\n\n生意红火，口碑传开。",
    "有人暗算她，她逃出账房躲避追捕。\n\n藏身柴房，甩开追兵。\n\n有惊无险，化险为夷。",
    "退婚的误会加深，她敞开心扉。\n\n互诉心结，陪伴照顾他。\n\n心结解开，重归于好。",
    "供货被截胡，她当场翻脸叫板。\n\n双方对峙，她反击。\n\n对方颜面扫地，灰溜溜离开。",
    "身世之谜浮现，她暗中调查走访。\n\n真相大白，另有隐情。\n\n风雨欲来，暗流涌动。",
    "两难之下只能选一个，她作出选择。\n\n咬牙答应，孤注一掷。\n\n付出代价，损失惨重。",
]


def test_skeleton_calibration_identical_vs_varied_accounting():
    """校准：同构样本同构率=1；同为会计题材但推进/解决不同则低位。

    旧版单字关键词（账/查）会把异构样本也判 100% 同构（83/83 实证）。
    """
    same = [{"chapter_number": i, "content": _SAME} for i in range(1, 21)]
    varied = [{"chapter_number": i + 1,
               "content": _VARIED_TEMPLATES[i % len(_VARIED_TEMPLATES)]}
              for i in range(24)]
    assert pp.structure_fingerprint(same)["same_structure_ratio"] >= 0.9
    r = pp.structure_fingerprint(varied)
    assert r["same_structure_ratio"] < 0.25, r
    assert not r["evidence"]


def test_score_breakdown_and_delta_explainable():
    same = [{"chapter_number": i, "content": _SAME} for i in range(1, 21)]
    varied = [{"chapter_number": i + 1,
               "content": _VARIED_TEMPLATES[i % len(_VARIED_TEMPLATES)]}
              for i in range(24)]
    before = pp.signing_readiness(same)
    after = pp.signing_readiness(varied)
    assert before["score_breakdown"]
    assert abs(100 - sum(b["deduct"] for b in before["score_breakdown"])
               - before["score"]) < 0.2
    delta = pp.compare_readiness(before, after)
    skeleton = next(d for d in delta if d["key"] == "skeleton")
    assert skeleton["score_delta"] > 10  # 骨架改善贡献可单独解释


def test_completeness_unknown_unfinished_finished():
    ch = [{"chapter_number": i, "content": "她查账。\n\n核对账目。\n\n"
           "证据确凿，当场认罪，尘埃落定，真相大白，从此过上安稳日子。"}
          for i in range(1, 6)]
    assert pp.completeness_check(ch, None)["status"] == "unknown"
    assert "确认" in pp.completeness_check(ch, None)["evidence"]
    assert pp.completeness_check(ch, False)["score"] < 30
    assert pp.completeness_check(ch, True)["score"] >= 80
    # 第三轮规则隔离：完本模式未确认完结须提示；未知模式不套完结
    r = pp.signing_readiness(ch, signing_mode="complete")
    assert any(f["kind"] == "completeness" for f in r["fixes"])
    assert r["completeness"]["status"] == "unknown"
    r2 = pp.signing_readiness(ch)
    assert not any(f["kind"] == "completeness" for f in r2["fixes"])


def test_synopsis_and_innovation_detection():
    syn = "随后他去了集市。接着他买了东西。于是他回家了。就这样一天过去了。"
    assert pp.synopsis_style_ratio(syn)["ratio"] >= 0.75
    varied = [{"chapter_number": i + 1,
               "content": _VARIED_TEMPLATES[i % len(_VARIED_TEMPLATES)]}
              for i in range(24)]
    same = [{"chapter_number": i, "content": _SAME} for i in range(1, 21)]
    assert pp.signing_readiness(varied, is_finished=True)["innovation"]["score"] \
        > pp.signing_readiness(same, is_finished=True)["innovation"]["score"]


def test_semi_serial_skips_completeness_checks_water():
    ch = [{"chapter_number": i, "content": _SAME} for i in range(1, 21)]
    r = pp.signing_readiness(ch, signing_mode="semi_serial")
    keys = [b["key"] for b in r["score_breakdown"]]
    assert "water" in keys and "completeness" not in keys
    assert not any(f["kind"] == "completeness" for f in r["fixes"])
    assert r["water"]["risk_score"] > 0
