"""签约整改第三批：开篇前三章专项/书名简介候选封面/签约前清单。"""
from pathlib import Path

import pytest

from app import detemplate, publishing
from helpers import data

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[2]

WEAK_OPENING = (
    "青云宗位于大陆东边，宗门有三千弟子，境界分为练气筑基结丹元婴，"
    "势力错综复杂，历史源远流长。林知遥是外门弟子，每天做着杂活，"
    "日子平平无奇。宗门有外门内门之分，长老们各管一摊，"
    "弟子们按月领灵石，山下有市集，市集里什么都有。") * 3


def _ch(num, text):
    return {"_id": f"oc{num}", "chapter_number": num,
            "title": f"第{num}章", "content": text, "status": "ARCHIVED"}


def test_opening3_scope_and_diagnosis():
    chapters = [_ch(i, WEAK_OPENING) for i in (1, 2, 3, 4)]
    assert [c["chapter_number"] for c in
            detemplate.select_scope(chapters, "opening3")] == [1, 2, 3]
    assert "opening3" in detemplate.SCOPES
    diag = detemplate.diagnose_chapters(chapters[:3], opening_focus=True)
    cats = [x["category"] for d in diag.values() for x in d["categories"]]
    assert any(c.startswith("开篇专项") for c in cats), cats
    assert not diag["oc1"]["qualified"]
    # 不开专项时没有开篇分类
    plain = detemplate.diagnose_chapters(chapters[:3])
    plain_cats = [x["category"] for d in plain.values()
                  for x in d["categories"]]
    assert not any(c.startswith("开篇专项") for c in plain_cats)


def test_normalize_meta_candidates_fallback():
    project = {"name": "报销宗门", "genre": "玄幻",
               "description": "外门账房手握报销系统，宗门烂账一笔笔算清。"}
    out = publishing.normalize_meta_candidates(
        {"title": "报销宗门", "description": project["description"]},
        project)
    assert out["title_candidates"] == ["报销宗门"]
    assert out["candidates_source"] == "首选兜底"
    assert "报销宗门" in out["cover_prompt"]
    assert out["cover_negative_prompt"]
    rich = publishing.normalize_meta_candidates({
        "title": "甲", "description": "乙" * 30,
        "title_candidates": ["甲", "乙书", "丙书"],
        "description_candidates": ["乙" * 30, "丁" * 30],
        "cover_prompt": "竖版封面提示词"}, project)
    assert rich["title_candidates"] == ["甲", "乙书", "丙书"]
    assert rich["candidates_source"] == "模型生成"
    assert rich["cover_prompt"] == "竖版封面提示词"


async def _seed(api):
    db = api["db"]
    pid = "proj_signing"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "报销宗门", "genre": "玄幻",
         "description": "外门账房手握报销系统，宗门烂账一笔笔算清，"
                        "掌门长老全被拿捏。", "status": "active"})
    for i in (1, 2):
        cid = f"sc{i}"
        await db.col("chapters").insert_one({
            "_id": cid, "project_id": pid, "chapter_number": i,
            "title": "同名标题" if i == 2 else f"账房第{i}事",
            "status": "PUBLISHED", "content": WEAK_OPENING,
            "version_count": 3, "platform_replace_pending": i == 1})
        await db.col("chapter_versions").insert_one({
            "_id": f"ver_{cid}_3", "chapter_id": cid, "project_id": pid,
            "chapter_number": i, "version_number": 3,
            "title": f"账房第{i}事", "content": WEAK_OPENING,
            "source": "detemplate_polish",
            "ai_risk_before": 30.0, "ai_risk_after": 25.0})
    # 第2章标题与第1章计划外重复：改成同名制造重复组
    await db.col("chapters").update_one(
        {"_id": "sc1"}, {"$set": {"title": "同名标题"}})
    return pid


async def test_signing_checklist_and_meta_candidates(api):
    db = api["db"]
    pid = await _seed(api)
    checklist = await publishing.signing_checklist(
        db, pid, signing_mode="semi_serial")
    keys = {i["key"]: i for i in checklist["items"]}
    assert keys["word_count"]["ok"] is False  # 远未满30万
    assert "还差" in keys["word_count"]["detail"]
    assert keys["duplicate_titles"]["ok"] is False
    assert keys["meta_candidates"]["ok"] is False
    assert checklist["ready"] is False
    assert checklist["grade_counts"]["improved"] == 2
    assert "别浪费签约机会" in checklist["advice"]

    # 生成候选（mock 模型）落项目，清单随之更新
    client, base = api["client"], api["api"]
    made = data(await client.post(
        base + f"/publishing/projects/{pid}/meta-candidates", json={}))
    assert len(made["title_candidates"]) == 5
    assert len(made["description_candidates"]) == 3
    assert "青铜密钥" in made["cover_prompt"]
    project = await db.col("projects").find_one({"_id": pid})
    assert project["publish_meta_candidates"]["cover_prompt"]
    got = data(await client.get(
        base + f"/publishing/projects/{pid}/signing-checklist"
               "?signing_mode=semi_serial"))
    keys2 = {i["key"]: i for i in got["items"]}
    assert keys2["meta_candidates"]["ok"] is True
    assert got["meta_candidates"]["title_candidates"]


def test_batch_c_ui_entries():
    vue = (ROOT / "frontend/src/views/Publishing.vue").read_text(
        encoding="utf-8")
    for needle in ("开篇前三章专项打磨", "opening3", "签约前清单",
                   "生成书名/简介候选+封面提示词", "signing-checklist",
                   "meta-candidates", "封面提示词"):
        assert needle in vue, needle
    agents_src = (ROOT / "backend/app/agents.py").read_text(
        encoding="utf-8")
    assert "开篇前三章专项" in agents_src
    assert "title_candidates" in agents_src
