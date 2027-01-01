"""第四轮小修复回归：major 须语义解决才正式采用 + 复审协议 + A-H 标注。

不新增 Agent、不改真实正文、不投稿；合成文本 + mock 逐问题复审。
"""
import pytest

from app import detemplate, platform_precheck
from tests.test_review_round2 import BASE, CLEAN, CLICHE, _ch, resolved_entry

pytestmark = pytest.mark.anyio

MAJOR = [{"category": "套话堆叠", "severity": "major",
          "evidence": "他不禁心中一震，嘴角微微上扬", "interpretation": "套话"}]
CRITICAL = [{**MAJOR[0], "severity": "critical"}]
# minor：抽象抒情代替细节（CATEGORY_SEVERITY 默认 minor）
ABSTRACT = ("他心中涌起无尽的悲伤，命运的齿轮缓缓转动，"
            "岁月如歌，时光荏苒，灵魂深处泛起涟漪。") * 40
MINOR = [{"category": "抽象抒情代替细节", "severity": "minor",
          "evidence": "他心中涌起无尽的悲伤", "interpretation": "抽象"}]


def test_major_signal_removed_pending_not_adopted():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 95},
                                 60, 10, diagnosis=MAJOR,
                                 before_text=CLICHE, after_text=CLEAN)
    assert d["problem_states"][0]["status"] == "signal_removed"
    assert not d["accept"] and d["pending_semantic_review"]
    assert d["adoption_status"] == "pending_semantic_review"
    assert d["pending_categories"] == ["套话堆叠"]
    assert not d["substantive_improvement"]
    # 待复审不标明显改善、不推荐导出替换
    eff = {"before_composite": 50, "after_composite": 90,
           "decision": d["adoption_status"],
           "problem_states": d["problem_states"]}
    g = detemplate.grade_polish_effect(60, 10, eff)
    assert g["effect_grade"] == "unchanged" and not g["export_recommended"]


def test_critical_signal_removed_pending_not_adopted():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 95},
                                 60, 10, diagnosis=CRITICAL,
                                 before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"] and d["pending_semantic_review"]
    after = {**BASE, "quality_total": 95,
             "resolved_diagnoses": [resolved_entry("套话堆叠")]}
    d2 = detemplate.choose_better(BASE, after, 60, 10, diagnosis=CRITICAL,
                                  before_text=CLICHE, after_text=CLEAN)
    assert d2["accept"] and d2["adoption_status"] == "accepted"


def test_minor_signal_removed_deterministic_improvement():
    d = detemplate.choose_better(BASE, {**BASE, "quality_total": 88},
                                 50, 10, diagnosis=MINOR,
                                 before_text=ABSTRACT, after_text=CLEAN)
    assert d["problem_states"][0]["status"] == "signal_removed"
    assert d["accept"] and not d["pending_semantic_review"]
    assert d["deterministic_improvement_categories"] == ["抽象抒情代替细节"]
    assert d["resolved_categories"] == []  # 确定性改善≠语义解决
    eff = {"before_composite": 50, "after_composite": 70,
           "decision": d["adoption_status"],
           "problem_states": d["problem_states"]}
    assert detemplate.grade_polish_effect(
        50, 10, eff)["effect_grade"] == "improved"


def test_resolved_protocol_validation_fail_closed():
    # 纯字符串名单（旧格式）不再构成语义解决
    valid, errors = detemplate.validate_resolved_diagnoses(
        ["套话堆叠"], MAJOR, CLICHE, CLEAN)
    assert valid == [] and errors
    # 缺字段/证据非逐字/低置信/未知分类/重复，一律无效
    bad = [
        {"category": "套话堆叠", "status": "semantically_resolved"},
        resolved_entry("套话堆叠", after_evidence="新稿里没有这句话"),
        resolved_entry("套话堆叠", confidence=0.3),
        resolved_entry("不存在的分类"),
        resolved_entry("套话堆叠", before_evidence="原稿里没有这句话"),
    ]
    for entry in bad:
        valid, errors = detemplate.validate_resolved_diagnoses(
            [entry], MAJOR, CLICHE, CLEAN)
        assert valid == [] and errors, entry
    valid, errors = detemplate.validate_resolved_diagnoses(
        [resolved_entry("套话堆叠"), resolved_entry("套话堆叠")],
        MAJOR, CLICHE, CLEAN)
    assert len(valid) == 1 and errors
    # 无效协议进选优：major 仍只待复审，错误可追溯
    after = {**BASE, "resolved_diagnoses": ["套话堆叠"]}
    d = detemplate.choose_better(BASE, after, 60, 10, diagnosis=MAJOR,
                                 before_text=CLICHE, after_text=CLEAN)
    assert not d["accept"] and d["pending_semantic_review"]
    assert d["resolved_validation_errors"]


def test_structured_semantic_resolved_major_adopted_traceable():
    after = {**BASE, "quality_total": 88,
             "resolved_diagnoses": [resolved_entry("套话堆叠")]}
    d = detemplate.choose_better(BASE, after, 60, 10, diagnosis=MAJOR,
                                 before_text=CLICHE, after_text=CLEAN)
    assert d["accept"] and d["substantive_improvement"]
    state = d["problem_states"][0]
    assert state["status"] == "semantically_resolved"
    assert state["before_evidence"] and state["after_evidence"]
    assert state["reasoning"] and state["confidence"] == 0.9
    assert d["resolved_diagnoses"][0]["category"] == "套话堆叠"
    # 复审判 unresolved：信号消失也拒绝
    after2 = {**BASE, "resolved_diagnoses": [
        resolved_entry("套话堆叠", status="unresolved")]}
    d2 = detemplate.choose_better(BASE, after2, 60, 10, diagnosis=MAJOR,
                                  before_text=CLICHE, after_text=CLEAN)
    assert not d2["accept"] and d2["unresolved_categories"] == ["套话堆叠"]


async def test_diagnosis_review_producer_protocol(api):
    # 提示词逐问题 + 协议字段齐全
    system, user = detemplate.diagnosis_review_prompt(MAJOR, CLICHE, CLEAN)
    assert "逐条" in system and "category=套话堆叠" in user
    for field in ("category", "status", "before_evidence",
                  "after_evidence", "reasoning", "confidence"):
        assert field in user
    # 生产者经 mock 模型输出并通过结构校验（resolved_diagnoses 唯一来源）
    out = await detemplate._diagnosis_semantic_review(
        api["db"], project_id="proj_x", task_id="task_x",
        diagnosis=MAJOR, before_text=CLICHE, after_text=CLEAN)
    assert out["validation_errors"] == []
    assert out["resolved_diagnoses"][0]["status"] == "semantically_resolved"
    assert out["model_attribution"]


def test_book_diagnosis_labeled_deterministic_risk_indicator():
    diag = platform_precheck.book_quality_diagnosis(
        [_ch(i, CLEAN) for i in range(1, 9)], signing_mode="semi_serial")
    assert diag["indicator_kind"] == "确定性文本风险指标"
    assert "非语义判定" in diag["indicator_note"]
    assert "不等于签约质量" in diag["indicator_note"]
    assert all(i["indicator_kind"] == "确定性文本风险指标"
               for i in diag["items"])
    empty = platform_precheck.book_quality_diagnosis([])
    assert empty["indicator_kind"] == "确定性文本风险指标"
