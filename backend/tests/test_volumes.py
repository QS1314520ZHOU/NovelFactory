"""分卷管理回归：默认卷、范围校验、章节归卷、大纲同步、拆章顺延、发布包分组。

背景：番茄是「卷→章」两级、卷可起标题；系统原只有大纲 volume_plan，
章节无分卷归属。全部在 novel_factory_test + mock 上。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.production import maybe_split_chapter
from app.publishing import prepare_publish_job
from app.utils import new_id, now
from app.volumes import (adjust_volumes_for_split, parse_chapter_range,
                         validate_volumes, volume_for_chapter, volumes_from_plan)
from helpers import create_project, data

SETTINGS = {"word_count_min": 2000, "word_count_max": 6000,
            "word_count_tolerance_ratio": 1.15, "word_count_split_ratio": 1.5}


def _para(i: int, n: int = 500) -> str:
    head = f"第{i}段林知遥推开账房的门，"
    return head + "字" * max(0, n - len(head))


def _text(paras: int, each: int = 500) -> str:
    return "\n\n".join(_para(i, each) for i in range(1, paras + 1))


# ---------- 纯函数 ----------
def test_validate_volumes_overlap_and_inverted_rejected():
    with pytest.raises(ValueError, match="重叠"):
        validate_volumes([
            {"number": 1, "title": "甲", "start_chapter": 1, "end_chapter": 50},
            {"number": 2, "title": "乙", "start_chapter": 50, "end_chapter": 90}])
    with pytest.raises(ValueError, match="结束章不能小于"):
        validate_volumes([{"number": 1, "start_chapter": 10, "end_chapter": 5}])
    with pytest.raises(ValueError, match="卷号不能重复"):
        validate_volumes([
            {"number": 1, "start_chapter": 1, "end_chapter": 9},
            {"number": 1, "start_chapter": 10, "end_chapter": None}])
    # 空 = 默认第一卷；标题可空
    assert validate_volumes([])[0]["start_chapter"] == 1
    ok = validate_volumes([{"number": 1, "title": "", "start_chapter": 1,
                            "end_chapter": None}])
    assert ok[0]["title"] == ""


def test_parse_range_and_plan_sync():
    assert parse_chapter_range("1-50") == (1, 50)
    assert parse_chapter_range("第51-100章") == (51, 100)
    assert parse_chapter_range("第101章起") == (101, None)
    assert parse_chapter_range("前期") == (None, None)
    vols = volumes_from_plan([
        {"volume": 1, "title": "外门账房", "chapters": "1-50", "summary": "起"},
        {"volume": 2, "title": "内门风云", "chapters": "第51章起", "summary": "承"},
        {"volume": 3, "title": "终局", "chapters": "后期", "summary": "合"},
    ])
    assert vols[0]["end_chapter"] == 50 and vols[1]["start_chapter"] == 51
    # 解析不了保留标题、范围待人工补，不编造
    assert vols[2]["title"] == "终局" and vols[2]["start_chapter"] is None
    assert volume_for_chapter(vols, 4)["display_name"] == "第一卷 外门账房" or \
        volume_for_chapter(vols, 4)["number"] == 1
    assert volume_for_chapter(vols, 60)["number"] == 2


def test_adjust_volumes_for_split_boundary():
    vols = [
        {"number": 1, "title": "甲", "start_chapter": 1, "end_chapter": 4, "summary": ""},
        {"number": 2, "title": "乙", "start_chapter": 5, "end_chapter": 9, "summary": ""},
        {"number": 3, "title": "丙", "start_chapter": 10, "end_chapter": None, "summary": ""},
    ]
    # 卷内拆（第2章）：第一卷结束+1，后续卷整体+1
    out = adjust_volumes_for_split(vols, 2)
    assert [(v["start_chapter"], v["end_chapter"]) for v in out] == [(1, 5), (6, 10), (11, None)]
    # 卷末章拆（第4章）：后半留第一卷，第一卷扩到5，第二卷从6起
    out = adjust_volumes_for_split(vols, 4)
    assert [(v["start_chapter"], v["end_chapter"]) for v in out] == [(1, 5), (6, 10), (11, None)]
    # 第二卷内拆：第一卷不动
    out = adjust_volumes_for_split(vols, 7)
    assert [(v["start_chapter"], v["end_chapter"]) for v in out] == [(1, 4), (5, 10), (11, None)]


# ---------- API：默认卷 / 保存校验 / 归卷筛选 ----------
@pytest.mark.anyio
async def test_default_volume_and_chapter_attribution(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, f"分卷项目{new_id()[:6]}")
    pid = p["id"]
    assert p["volumes"][0]["number"] == 1 and p["volumes"][0]["start_chapter"] == 1
    # 存量项目无 volumes 字段也默认第一卷
    await db.col("projects").update_one({"_id": pid}, {"$unset": {"volumes": ""}})
    got = data(await client.get(base + f"/projects/{pid}/volumes"))
    assert got["volumes"][0]["display_name"] == "第一卷"

    for n in (1, 2, 3, 4):
        await db.col("chapters").insert_one({
            "_id": new_id("chap_"), "project_id": pid, "chapter_number": n,
            "title": f"第{n}章标题", "content": "正文", "word_count": 10,
            "status": "PUBLISHED", "created_at": now(), "updated_at": now()})
    # 重叠拒绝（中文提示）
    bad = await client.put(base + f"/projects/{pid}/volumes", json={"volumes": [
        {"number": 1, "title": "甲", "start_chapter": 1, "end_chapter": 3},
        {"number": 2, "title": "乙", "start_chapter": 3, "end_chapter": None}]})
    assert bad.status_code == 400 and "重叠" in bad.json()["detail"]
    saved = data(await client.put(base + f"/projects/{pid}/volumes", json={"volumes": [
        {"number": 1, "title": "外门账房", "start_chapter": 1, "end_chapter": 2},
        {"number": 2, "title": "食堂烂账", "start_chapter": 3, "end_chapter": None}]}))
    assert saved["volumes_manual"] is True
    assert saved["volumes"][0]["display_name"].endswith("外门账房")
    # 章节列表归属 + 按卷筛选
    res = data(await client.get(base + "/chapters",
                                params={"project_id": pid, "volume": 2, "page_size": 50}))
    assert [c["chapter_number"] for c in res["items"]] == [3, 4]
    assert all(c["volume_display_name"].endswith("食堂烂账") for c in res["items"])
    res1 = data(await client.get(base + "/chapters",
                                 params={"project_id": pid, "page_size": 50}))
    assert res1["items"][0]["volume_number"] == 1


@pytest.mark.anyio
async def test_sync_from_plan_manual_not_overwritten(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, f"同步分卷{new_id()[:6]}")
    pid = p["id"]
    await db.col("story_bibles").insert_one({
        "_id": new_id("bible_"), "project_id": pid,
        "plan": {"volume_plan": [
            {"volume": 1, "title": "外门账房", "chapters": "1-50", "summary": "起"},
            {"volume": 2, "title": "内门风云", "chapters": "51-100", "summary": "承"}]},
        "created_at": now(), "updated_at": now()})
    res = data(await client.post(base + f"/projects/{pid}/volumes/sync-from-plan"))
    assert res["synced"] is True and len(res["volumes"]) == 2
    assert res["volumes"][1]["start_chapter"] == 51
    # 人工改后同步不覆盖
    data(await client.put(base + f"/projects/{pid}/volumes", json={"volumes": [
        {"number": 1, "title": "人工卷名", "start_chapter": 1, "end_chapter": None}]}))
    res2 = data(await client.post(base + f"/projects/{pid}/volumes/sync-from-plan"))
    assert res2["synced"] is False and res2["volumes"][0]["title"] == "人工卷名"


# ---------- 拆章顺延卷范围 ----------
@pytest.mark.anyio
async def test_split_shifts_volume_ranges(api):
    db = api["db"]
    p = await create_project(api, f"拆章分卷{new_id()[:6]}", target_chapters=10)
    pid = p["id"]
    await db.col("projects").update_one({"_id": pid}, {"$set": {
        "volumes": [
            {"number": 1, "title": "甲", "start_chapter": 1, "end_chapter": 1, "summary": ""},
            {"number": 2, "title": "乙", "start_chapter": 2, "end_chapter": None, "summary": ""}],
        "volumes_manual": True}})
    chapter_id = new_id("chap_")
    text = _text(20, 500)  # 10000 字，拆第1章（卷末章）
    await db.col("chapters").insert_one({
        "_id": chapter_id, "project_id": pid, "chapter_number": 1, "title": "账房夜话",
        "content": text, "word_count": 10000, "status": "REVIEWING",
        "created_at": now(), "updated_at": now()})
    checkpoint = {"stage": "review", "current_title": "账房夜话",
                  "current_content": text, "current_version_id": "ver_src",
                  "current_version_number": 1, "round": 0, "rework_count": 0}
    project = await db.col("projects").find_one({"_id": pid})
    res = await maybe_split_chapter(db, project, chapter_id, 1, checkpoint,
                                    SETTINGS, "task_split_vol")
    assert res["action"] == "split"
    proj = await db.col("projects").find_one({"_id": pid})
    # 后半（新第2章）留第一卷：第一卷扩到2，第二卷从3起
    assert [(v["start_chapter"], v["end_chapter"]) for v in proj["volumes"]] == [(1, 2), (3, None)]
    # 幂等重入不重复顺延
    checkpoint2 = {"stage": "review", "current_title": "账房夜话",
                   "current_content": text, "current_version_id": "ver_src",
                   "current_version_number": 1, "round": 0, "rework_count": 0}
    await maybe_split_chapter(db, proj, chapter_id, 1, checkpoint2,
                              SETTINGS, "task_split_vol")
    proj2 = await db.col("projects").find_one({"_id": pid})
    assert [(v["start_chapter"], v["end_chapter"]) for v in proj2["volumes"]] == [(1, 2), (3, None)]


# ---------- 发布包按卷分组 ----------
@pytest.mark.anyio
async def test_publish_package_grouped_by_volume(api):
    db = api["db"]
    p = await create_project(api, f"发布分卷{new_id()[:6]}", genre="仙侠",
                             description="外门账房弟子查账报销的长篇故事，简介足够长。")
    pid = p["id"]
    await db.col("projects").update_one({"_id": pid}, {"$set": {
        "volumes": [
            {"number": 1, "title": "外门账房", "start_chapter": 1, "end_chapter": 1, "summary": ""},
            {"number": 2, "title": "食堂烂账", "start_chapter": 2, "end_chapter": None, "summary": ""}],
        "volumes_manual": True}})
    for n in (1, 2):
        cid = new_id("chap_")
        comp_id = new_id("comp_")
        await db.col("compliance_checks").insert_one({
            "_id": comp_id, "project_id": pid, "chapter_id": cid, "passed": True,
            "version_number": 1, "created_at": now(), "updated_at": now()})
        # 发布包复检三路（二阶段审计）：质量/原创通过记录须齐全
        await db.col("reviews").insert_one({
            "_id": new_id("rev_"), "project_id": pid, "chapter_id": cid,
            "chapter_number": n, "passed": True, "version_number": 1,
            "total": 90, "issues": [], "created_at": now()})
        await db.col("originality_checks").insert_one({
            "_id": new_id("orig_"), "project_id": pid, "chapter_id": cid,
            "chapter_number": n, "passed": True, "version_number": 1,
            "risk_level": "低", "issues": [], "created_at": now()})
        await db.col("chapters").insert_one({
            "_id": cid, "project_id": pid, "chapter_number": n,
            "title": f"章节标题{n}", "content": "\n\n".join(f"第{n}章第{i}段" + chr(0x4e00 + n * 100 + i) * 380 for i in range(6)), "word_count": 2400,
            "status": "ARCHIVED", "version_count": 1, "compliance_check_id": comp_id,
            "summary": "摘要", "created_at": now(), "updated_at": now()})
    job = await prepare_publish_job(db, pid)
    pkg = Path(job["package_path"])
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    assert [v["display_name"].split()[-1] for v in manifest["volumes"]] == ["外门账房", "食堂烂账"]
    assert manifest["volumes"][0]["chapter_numbers"] == [1]
    assert manifest["volumes"][1]["chapter_numbers"] == [2]
    assert manifest["chapters"][0]["volume_number"] == 1
    assert manifest["chapters"][1]["volume_number"] == 2
    # 模型归属不进发布包文件
    assert "meta_attribution" not in manifest
    assert "meta_attribution" not in json.loads((pkg / "meta.json").read_text(encoding="utf-8"))
    info = (pkg / "publish_info.md").read_text(encoding="utf-8")
    assert "按卷分组" in info and "外门账房" in info and "食堂烂账" in info
    assert "卷名（番茄后台建卷填）：外门账房" in info
