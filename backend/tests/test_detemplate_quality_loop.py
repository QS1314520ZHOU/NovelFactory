"""润色质量闭环回归（ChatGPT评审+样章+源头防同构+开篇基准）。

独立测试库（api fixture），不改真实正文，不新增 Agent。
"""
from pathlib import Path

import pytest

from app import detemplate, platform_precheck
from app.agents import structure_rotation

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[2]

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


def _ch(i, content=CLICHE):
    return {"_id": f"c{i}", "chapter_number": i, "title": f"第{i}章",
            "content": content, "status": "ARCHIVED", "version_count": 1}


async def _seed(api, contents):
    db = api["db"]
    pid = "proj_quality_loop"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "测试书", "genre": "玄幻",
         "description": "x" * 30, "status": "active"})
    for i, content in enumerate(contents, 1):
        c = _ch(i, content)
        await db.col("chapters").insert_one({**c, "project_id": pid})
        await db.col("chapter_versions").insert_one(
            {"_id": f"ver_c{i}_1", "chapter_id": f"c{i}", "project_id": pid,
             "chapter_number": i, "version_number": 1, "title": c["title"],
             "content": content, "source": "draft"})
    return pid


def test_diagnose_classifies_with_evidence():
    diag = detemplate.diagnose_chapters([_ch(1), _ch(2, CLEAN)])
    assert not diag["c1"]["qualified"]
    cats = diag["c1"]["categories"]
    assert cats and all(c["evidence"] for c in cats)


def test_filter_chapter_ids_scope():
    chapters = [_ch(1), _ch(2), _ch(3)]
    assert [c["_id"] for c in
            detemplate._filter_chapter_ids(chapters, ["c2"])] == ["c2"]
    assert len(detemplate._filter_chapter_ids(chapters, None)) == 3


def test_choose_better_keeps_original_when_worse():
    before = {"quality_total": 90, "originality_risk": "低",
              "compliance_passed": True, "critical_count": 0,
              "major_count": 0}
    after = {**before, "quality_total": 70}
    decision = detemplate.choose_better(before, after, 20, 20)
    assert not decision["accept"] and decision["reasons"]


def test_choose_better_compliance_veto():
    before = {"quality_total": 80, "originality_risk": "低",
              "compliance_passed": True, "critical_count": 0,
              "major_count": 0}
    after = {**before, "quality_total": 99, "compliance_passed": False}
    assert not detemplate.choose_better(before, after, 50, 0)["accept"]


def test_readiness_is_text_risk_reference_only():
    readiness = platform_precheck.signing_readiness([_ch(1), _ch(2), _ch(3)])
    assert readiness["score_kind"] == "文本风险指标（非官方评分）"
    assert readiness["reference_only"] is True
    assert "非官方评分" in readiness["disclaimer"]
    assert readiness["semantic_diagnosis"]
    finding = readiness["semantic_diagnosis"][0]["findings"][0]
    assert finding["evidence"] and finding["category"]


def test_structure_rotation_from_chapter1_adjacent_different():
    names = [structure_rotation(i)["name"] for i in range(1, 17)]
    assert all(a != b for a, b in zip(names, names[1:]))
    assert len(set(names)) >= 6
    assert "不强制" in structure_rotation(1)["instruction"]
    assert "可完全不用" in structure_rotation(1)["instruction"]


def test_opening_benchmark_with_signed_samples():
    samples = [{"title": "已签约样本", "genre": "玄幻",
                "opening_text": CLEAN}]
    bench = platform_precheck.opening_benchmark([_ch(1)], samples)
    assert bench["benchmark"] and bench["reference_only"]
    assert bench["ours_first3"]["ai_risk"] > bench["benchmark"]["ai_risk"]


def test_opening_benchmark_no_text_not_fabricated():
    bench = platform_precheck.opening_benchmark(
        [_ch(1)], [{"title": "榜单书", "genre": "玄幻"}])
    assert bench["benchmark"] is None
    assert "不编造" in bench["note"]


def test_no_forced_flashback_misunderstanding_water_prompt():
    agents = (ROOT / "backend/app/agents.py").read_text(encoding="utf-8")
    assert "禁止为去模板强行倒叙、强行制造误会、强行注水" in agents
    assert "只改诊断问题" in agents or "只针对诊断分类问题修改" in agents


async def test_chapter_ids_range_effective_in_run(api):
    db = api["db"]
    pid = await _seed(api, [CLICHE, CLICHE, CLICHE])
    task = await detemplate.start_detemplate(
        db, pid, "all", 1, 0, chapter_ids=["c2"])
    assert task["payload"]["chapter_ids"] == ["c2"]
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 1
    c1 = await db.col("chapters").find_one({"_id": "c1"})
    c3 = await db.col("chapters").find_one({"_id": "c3"})
    assert c1["content"] == CLICHE and c3["content"] == CLICHE


async def test_empty_problem_set_does_not_degrade_full_book(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, [CLEAN, CLEAN, CLEAN])
    calls = {"n": 0}

    async def fake(db_, **kw):
        calls["n"] += 1
        return {"content": CLEAN, "title": "t", "model_attribution": None}
    monkeypatch.setattr(detemplate, "detemplate_agent", fake)
    monkeypatch.setattr(detemplate, "diagnose_chapters", lambda chapters, readiness=None, opening_focus=False: {
        c["_id"]: {"chapter_id": c["_id"],
                   "chapter_number": c["chapter_number"],
                   "qualified": True, "categories": [], "ai_risk": 0}
        for c in chapters})
    task = await detemplate.start_detemplate(db, pid, "all", 2, 0)
    result = await detemplate.run_detemplate(db, task)
    # 诊断全合格/问题集为空：不调用改写、不退化全书
    assert calls["n"] == 0
    assert result["polished_count"] == 0
    assert result["qualified_skipped_count"] >= 1


async def test_only_unqualified_modified_and_effect_traceable(api):
    db = api["db"]
    pid = await _seed(api, [CLICHE, CLEAN])
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 1, result
    assert result["qualified_skipped_count"] == 1
    effects = [e for e in result["per_chapter_effect"] if e["ok"]]
    assert effects and effects[0]["diagnosis"]
    assert effects[0]["effect"]["decision"] == "accepted"
    latest = await detemplate.latest_detemplate(db, pid)
    row = [r for r in latest["checkpoint"]["results"] if r.get("ok")][0]
    assert row["before_review"]["quality_scores"]
    assert row["after_review"]["compliance_passed"] is True
    assert row["after_review"]["originality_risk"]


async def test_worse_rewrite_keeps_original(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, [CLICHE])

    async def fake(db_, **kw):
        return {"content": CLICHE, "title": "t", "model_attribution": None}

    async def bad_review(db_, **kw):
        # 新稿复审明显更差（version_number 大的是新稿）
        total = 50 if kw["version_number"] > 1 else 95
        return {"quality_scores": {"plot_advance": total},
                "quality_total": total, "originality_risk": "低",
                "compliance_passed": True, "critical_count": 0,
                "major_count": 0, "issues": []}
    monkeypatch.setattr(detemplate, "detemplate_agent", fake)
    monkeypatch.setattr(detemplate, "_independent_review", bad_review)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 0
    assert result["kept_original_count"] == 1
    ch = await db.col("chapters").find_one({"_id": "c1"})
    assert ch["content"] == CLICHE


async def test_sample_first3_validation_report(api):
    db = api["db"]
    pid = await _seed(api, [CLICHE, CLICHE, CLICHE, CLICHE])
    task = await detemplate.start_detemplate(db, pid, "first3", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    sample = result["sample_validation"]
    assert sample and sample["sample_chapters"] == [1, 2, 3]
    assert sample["reference_only"] is True
    assert "recommend_full_book" in sample
    c4 = await db.col("chapters").find_one({"_id": "c4"})
    assert c4["content"] == CLICHE


async def test_resume_recomputes_chapter_ids(api):
    db = api["db"]
    pid = await _seed(api, [CLICHE, CLICHE, CLICHE])
    task = await detemplate.start_detemplate(
        db, pid, "all", 1, 0, chapter_ids=["c1", "c2", "c3"])
    resumed = await detemplate.resume_detemplate(
        db, pid, "first3", 1, 0, chapter_ids=["c2"])
    assert resumed["_id"] == task["_id"]
    assert resumed["payload"]["chapter_ids"] == ["c2"]
