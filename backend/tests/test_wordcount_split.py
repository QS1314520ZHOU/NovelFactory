"""字数容忍带 + 设置即时生效 + 严重超量自动拆章回归测试。

背景：第1章恢复开头后 6312 字超 6000 上限被 major 卡死、返工越改越长；
改设置救场又因缓存/任务快照读到旧值，90 分稿 FAILED。
全部在 novel_factory_test + mock 上。
"""
from __future__ import annotations

import pytest

from app.checks import quality_heuristics
from app.db import Database
from app.production import enqueue_task, find_split_point, maybe_split_chapter
from app.utils import new_id, now
from helpers import create_project, data, set_settings

SETTINGS = {"word_count_min": 2000, "word_count_max": 6000,
            "word_count_tolerance_ratio": 1.15, "word_count_split_ratio": 1.5}


def _para(i: int, n: int = 500) -> str:
    head = f"第{i}段林知遥推开账房的门，"
    return head + "字" * max(0, n - len(head))


def _text(paras: int, each: int = 500) -> str:
    return "\n\n".join(_para(i, each) for i in range(1, paras + 1))


# ---------- 1. 容忍带 ----------
def test_tolerance_band_minor_not_blocking():
    # 6312/6000：容忍带内只记 minor（确定性 major 才会阻断，minor 不触发返工）
    text = _text(12, 526)  # 6312 字
    h = quality_heuristics(text, word_count_min=2000, word_count_max=6000,
                           word_count_tolerance_ratio=1.15)
    assert h["word_count"] == 6312
    wc_issues = [i for i in h["issues"] if "字" in i["evidence"] and "容忍" in i["evidence"]]
    assert len(wc_issues) == 1 and wc_issues[0]["severity"] == "minor"


def test_over_tolerance_band_major():
    text = _text(14, 500)  # 7000 > 6900 容忍上限
    h = quality_heuristics(text, word_count_min=2000, word_count_max=6000,
                           word_count_tolerance_ratio=1.15)
    wc_issues = [i for i in h["issues"] if "容忍上限" in i["evidence"]]
    assert len(wc_issues) == 1 and wc_issues[0]["severity"] == "major"


def test_tolerance_ratio_configurable():
    # 倍率调到 1.0 = 无容忍，6312 立即 major
    text = _text(12, 526)
    h = quality_heuristics(text, word_count_min=2000, word_count_max=6000,
                           word_count_tolerance_ratio=1.0)
    wc_issues = [i for i in h["issues"] if "容忍上限" in i["evidence"]]
    assert len(wc_issues) == 1 and wc_issues[0]["severity"] == "major"
    # 倍率 1.3 时 7000 也在容忍带内
    h2 = quality_heuristics(_text(14, 500), word_count_min=2000, word_count_max=6000,
                            word_count_tolerance_ratio=1.3)
    wc2 = [i for i in h2["issues"] if "容忍" in i["evidence"]]
    assert len(wc2) == 1 and wc2[0]["severity"] == "minor"


@pytest.mark.anyio
async def test_tolerance_settings_validation(api):
    client, base = api["client"], api["api"]
    bad = await client.put(base + "/settings",
                           json={"values": {"word_count_tolerance_ratio": 2.0}})
    assert bad.status_code == 400
    bad2 = await client.put(base + "/settings",
                            json={"values": {"word_count_tolerance_ratio": 1.4,
                                             "word_count_split_ratio": 1.3}})
    assert bad2.status_code == 400  # 拆章倍率必须大于容忍倍率
    ok = await set_settings(api, {"word_count_tolerance_ratio": 1.2})
    assert ok["word_count_tolerance_ratio"] == 1.2


# ---------- 2. 设置即时生效 ----------
@pytest.mark.anyio
async def test_settings_immediate_same_and_cross_process(api):
    db = api["db"]
    await db.set_setting("word_count_max", 6000)
    assert (await db.get_settings())["word_count_max"] == 6000  # 填缓存
    # 同进程保存后立即读新值
    await set_settings(api, {"word_count_max": 7000})
    assert (await db.get_settings())["word_count_max"] == 7000
    # 跨进程：另一 Database 实例保存，本实例下一次读即失效（版本号校验，不等 30s TTL）
    from app import config as _cfg
    other = Database(_cfg.MONGODB_URI, "novel_factory_test")
    try:
        await other.set_setting("word_count_max", 8000)
    finally:
        await other.close()
    assert (await db.get_settings())["word_count_max"] == 8000


# ---------- 3. 自动拆章 ----------
def test_find_split_point():
    point = find_split_point(_text(20, 500), word_count_min=2000,
                             word_count_max=6000, tolerance_ratio=1.15)
    assert point and point["part1_words"] >= 2000 and point["part2_words"] >= 2000
    assert point["part1_words"] + point["part2_words"] == 10000
    # 单段无边界：不拆
    assert find_split_point("字" * 10000, word_count_min=2000,
                            word_count_max=6000) is None
    # 后半不足最少字数：不拆
    assert find_split_point(_text(3, 500) + "\n\n" + _para(9, 8500),
                            word_count_min=2000, word_count_max=6000) is None


async def _setup_split(api, *, later_status=None):
    db = api["db"]
    p = await create_project(api, f"拆章项目{new_id()[:6]}", target_chapters=10)
    pid = p["id"]
    for n in (1, 2, 3):
        await db.col("chapter_plans").insert_one({
            "_id": new_id("plan_"), "project_id": pid, "chapter_number": n,
            "title": f"原计划{n}", "status": "planned",
            "created_at": now(), "updated_at": now()})
    pending, _ = await enqueue_task(db, pid, "write_chapter", {"chapter_number": 2},
                                    idempotency_key="auto-write:2")
    chapter_id = new_id("chap_")
    text = _text(20, 500)  # 10000 字 >= 6000*1.5
    await db.col("chapters").insert_one({
        "_id": chapter_id, "project_id": pid, "chapter_number": 1, "title": "账房夜话",
        "content": text, "word_count": 10000, "status": "REVIEWING",
        "created_at": now(), "updated_at": now()})
    if later_status:
        await db.col("chapters").insert_one({
            "_id": new_id("chap_"), "project_id": pid, "chapter_number": 2,
            "title": "已写章", "content": "正文", "status": later_status,
            "created_at": now(), "updated_at": now()})
    checkpoint = {"stage": "review", "current_title": "账房夜话",
                  "current_content": text, "current_version_id": "ver_src",
                  "current_version_number": 1, "round": 0, "rework_count": 0}
    project = await db.col("projects").find_one({"_id": pid})
    return db, project, chapter_id, checkpoint, pending, text


@pytest.mark.anyio
async def test_severe_overage_splits_and_shifts(api):
    db, project, chapter_id, checkpoint, pending, text = await _setup_split(api)
    res = await maybe_split_chapter(db, project, chapter_id, 1, checkpoint,
                                    SETTINGS, "task_split_test")
    assert res["action"] == "split" and res["new_chapter_number"] == 2
    # 内容不丢：前半 + 后半 = 原文
    new_ch = await db.col("chapters").find_one(
        {"project_id": project["_id"], "chapter_number": 2})
    assert new_ch and new_ch["auto_split"]["status"] == "split_in"
    assert checkpoint["current_content"] + "\n\n" + new_ch["content"] == text
    assert checkpoint["current_version_number"] == 2
    # 计划顺延：拆分计划占 2，原 2->3、原 3->4
    plans = {p["chapter_number"]: p async for p in db.col("chapter_plans").find(
        {"project_id": project["_id"]})}
    assert plans[2].get("source") == "auto_split"
    assert plans[3]["title"] == "原计划2" and plans[4]["title"] == "原计划3"
    # 待排队任务顺延 + 目标章数 +1
    t = await db.col("agent_tasks").find_one({"_id": pending["_id"]})
    assert t["payload"]["chapter_number"] == 3
    assert t["idempotency_key"] == "auto-write:3"
    proj = await db.col("projects").find_one({"_id": project["_id"]})
    assert proj["target_chapters"] == 11
    # 后半章独立任务已排队；拆章记录完成
    split_task = await db.col("agent_tasks").find_one(
        {"project_id": project["_id"], "payload.chapter_number": 2,
         "status": "PENDING"})
    assert split_task
    record = await db.col("chapter_splits").find_one({"_id": res["record_id"]})
    assert record["status"] == "completed" and "严重超量" in record["reason"]

    # 幂等：同版本全文重复触发不重复拆/不重复顺延
    checkpoint2 = {"stage": "review", "current_title": "账房夜话",
                   "current_content": text, "current_version_id": "ver_src",
                   "current_version_number": 1, "round": 0, "rework_count": 0}
    res2 = await maybe_split_chapter(db, project, chapter_id, 1, checkpoint2,
                                     SETTINGS, "task_split_test")
    assert res2["action"] in ("split", "already")
    assert checkpoint2["current_content"] == checkpoint["current_content"]
    proj2 = await db.col("projects").find_one({"_id": project["_id"]})
    assert proj2["target_chapters"] == 11
    assert await db.col("chapters").count_documents(
        {"project_id": project["_id"]}) == 2
    assert await db.col("chapter_plans").count_documents(
        {"project_id": project["_id"]}) == 4


@pytest.mark.anyio
async def test_slight_overage_no_split(api):
    db, project, chapter_id, checkpoint, _pending, _text_full = await _setup_split(api)
    checkpoint["current_content"] = _text(12, 526)  # 6312，容忍带内
    res = await maybe_split_chapter(db, project, chapter_id, 1, checkpoint,
                                    SETTINGS, "task_x")
    assert res["action"] == "none"
    assert await db.col("chapter_splits").count_documents({}) == 0


@pytest.mark.anyio
async def test_no_split_point_blocked(api):
    db, project, chapter_id, checkpoint, _pending, _t = await _setup_split(api)
    checkpoint["current_content"] = "字" * 10000  # 单段无边界
    res = await maybe_split_chapter(db, project, chapter_id, 1, checkpoint,
                                    SETTINGS, "task_x")
    assert res["action"] == "blocked" and "拆分点" in res["reason"]
    ch = await db.col("chapters").find_one({"_id": chapter_id})
    assert ch["auto_split"]["status"] == "blocked"  # 前端可见留痕


@pytest.mark.anyio
async def test_later_archived_chapter_blocks_split(api):
    db, project, chapter_id, checkpoint, _pending, _t = await _setup_split(
        api, later_status="ARCHIVED")
    res = await maybe_split_chapter(db, project, chapter_id, 1, checkpoint,
                                    SETTINGS, "task_x")
    assert res["action"] == "blocked" and "无法安全顺延" in res["reason"]
    # 已归档章号未动、计划未顺延
    later = await db.col("chapters").find_one(
        {"project_id": project["_id"], "chapter_number": 2})
    assert later["status"] == "ARCHIVED" and later["title"] == "已写章"
    assert await db.col("chapter_plans").count_documents(
        {"project_id": project["_id"], "chapter_number": 4}) == 0
