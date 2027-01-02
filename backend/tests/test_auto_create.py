"""自动选题并创作：配置保存、开关开/关、费用上限、前后端配置项全量对齐。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.auto_create import candidate_route, maybe_auto_create
from app.config import DEFAULT_SETTINGS
from app.utils import new_id, now
from helpers import data

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.anyio


async def _candidate(db, *, score=90, expandability=80, title="高分候选"):
    doc = {
        "_id": new_id("topic_"), "batch_id": new_id("batch_"),
        "project_id": None, "title": title, "genre": "玄幻",
        "premise": "主角靠账本翻盘", "core_conflict": "账目与权力",
        "protagonist": "账房弟子", "hook": "第一笔账",
        "originality_notes": "", "target_audience": "男频",
        "scores": {"expandability": expandability},
        "total_score": score, "status": "candidate",
        "source": "市场研究", "created_at": now(), "updated_at": now(),
    }
    await db.col("topic_candidates").insert_one(doc)
    return doc


async def test_save_auto_create_settings(api):
    client, base = api["client"], api["api"]
    r = await client.put(base + "/settings", json={"values": {
        "auto_create_from_topics": False,
        "auto_create_min_score": 85,
        "auto_create_max_per_run": 2,
    }})
    assert r.status_code == 200, r.text
    saved = data(r)
    assert saved["auto_create_from_topics"] is False
    assert saved["auto_create_min_score"] == 85
    assert saved["auto_create_max_per_run"] == 2
    # 未知配置项文案不直出英文字段名
    r = await client.put(base + "/settings",
                         json={"values": {"no_such_setting_xyz": 1}})
    assert r.status_code == 400
    assert "no_such_setting_xyz" not in r.text


async def test_auto_create_off_creates_nothing(api):
    db = api["db"]
    await _candidate(db)
    assert await maybe_auto_create(db) == []
    assert await db.col("projects").count_documents({}) == 0
    assert await db.col("short_stories").count_documents({}) == 0


async def test_auto_create_on_long_and_short(api):
    db = api["db"]
    await db.set_setting("auto_create_from_topics", True)
    await db.set_setting("auto_create_max_per_run", 2)
    long_c = await _candidate(db, score=92, expandability=85, title="长篇候选")
    short_c = await _candidate(db, score=90, expandability=40, title="短篇候选")
    await _candidate(db, score=70, expandability=85, title="低分候选")
    created = await maybe_auto_create(db)
    assert {c["kind"] for c in created} == {"long", "short"}
    assert await db.col("projects").count_documents({}) == 1
    assert await db.col("short_stories").count_documents({}) == 1
    assert await db.col("agent_tasks").count_documents(
        {"task_type": "plan_novel"}) == 1
    assert await db.col("agent_tasks").count_documents(
        {"task_type": "write_short_story"}) == 1
    for cand in (long_c, short_c):
        doc = await db.col("topic_candidates").find_one({"_id": cand["_id"]})
        assert doc["status"] == "adopted"
    # 重复触发不重复创建
    assert await maybe_auto_create(db) == []
    assert await db.col("projects").count_documents({}) == 1
    assert await db.col("short_stories").count_documents({}) == 1


async def test_auto_create_budget_cap(api):
    db = api["db"]
    await db.set_setting("auto_create_from_topics", True)
    await db.set_setting("global_cost_limit", 1.0)
    await db.col("model_usage").insert_one(
        {"_id": new_id("usage_"), "cost": 2.0, "created_at": now()})
    await _candidate(db)
    assert await maybe_auto_create(db) == []
    assert await db.col("projects").count_documents({}) == 0


def test_settings_keys_aligned_frontend_backend():
    vue = (ROOT / "frontend/src/views/Settings.vue").read_text(encoding="utf-8")
    block = re.search(r"const values = reactive.*?\n\}\)", vue, re.S).group(0)
    keys = re.findall(r"^  (\w+):", block, re.M)
    assert [k for k in keys if k not in DEFAULT_SETTINGS] == []
    # 后端其余四项由发布策略（固定关闭）与模型管理页单独处理，不进设置页 values
    elsewhere = {"auto_publish_enabled", "publish_mode",
                 "model_assignments", "default_model_id",
                 "feedback_genre_weights"}  # 题材真实权重由数据闭环页维护
    assert [k for k in DEFAULT_SETTINGS
            if k not in keys and k not in elsewhere] == []
    market = (ROOT / "frontend/src/views/Market.vue").read_text(encoding="utf-8")
    for key in re.findall(r"put\('/api/settings'.*?\{([^}]*)\}", market, re.S):
        for k in re.findall(r"(\w+):", key):
            if k != "values":
                assert k in DEFAULT_SETTINGS, k
    assert "auto_create_from_topics" in keys


async def _toutiao_candidate(db, type_key, label, *, score=95):
    doc = await _candidate(db, score=score, expandability=30,
                           title=f"【{label}】热点事件")
    await db.col("topic_candidates").update_one(
        {"_id": doc["_id"]},
        {"$set": {"source": "头条热点", "toutiao_type": type_key}})
    return doc


async def test_toutiao_topics_routed_by_type(api):
    """热点四类（含存量短素材/长篇题材）一律只留头条，绝不建短故事/长篇。"""
    db = api["db"]
    await db.set_setting("auto_create_from_topics", True)
    await db.set_setting("auto_create_max_per_run", 5)
    cands = [
        await _toutiao_candidate(db, "micro_opinion", "微头条观点"),
        await _toutiao_candidate(db, "news_analysis", "资讯解读"),
        await _toutiao_candidate(db, "short_story_material", "短故事素材"),
        await _toutiao_candidate(db, "long_novel_topic", "长篇题材"),
    ]
    created = await maybe_auto_create(db, [c["_id"] for c in cands])
    assert created == []
    assert await db.col("short_stories").count_documents({}) == 0
    assert await db.col("projects").count_documents({}) == 0
    assert await db.col("agent_tasks").count_documents({}) == 0
    for cand in cands:
        doc = await db.col("topic_candidates").find_one({"_id": cand["_id"]})
        assert doc["status"] == "candidate"  # 只落候选，未被采用生成
        assert doc["routed_to"] == "toutiao"
        assert "short_story_id" not in doc
        assert "auto_create_claimed_at" not in doc


def test_candidate_route_hotspot_signals():
    """热点各信号全 toutiao；非热点小说市场候选维持可扩展性分流。"""
    base = {"source": "市场研究", "title": "账房弟子翻盘记",
            "scores": {"expandability": 85}}
    assert candidate_route(base) == "long"
    assert candidate_route({**base, "scores": {"expandability": 40}}) == "short"
    assert candidate_route({**base, "scores": {}}) == "short"
    hotspot_variants = [
        {"source": "头条热点"},
        {"source": "热点资讯"},
        {"source": "今日头条"},
        {"toutiao_type": "micro_opinion"},
        {"toutiao_type": "news_analysis"},
        {"toutiao_type": "short_story_material"},
        {"toutiao_type": "long_novel_topic"},
        {"title": "【微头条观点】小米SU7"},
        {"title": "【资讯解读】小米SU7"},
        {"title": "【短故事素材】金正恩"},
        {"title": "【长篇题材】小米SU7"},
        {"evidence": {"event_title": "小米SU7发布"}},
        {"toutiao_dedupe_key": "abc"},
    ]
    for variant in hotspot_variants:
        # 即使可扩展性低（旧分流会建短故事）也一律 toutiao
        cand = {**base, "scores": {"expandability": 10}, **variant}
        assert candidate_route(cand) == "toutiao", variant


async def test_partial_claimed_hotspot_released_not_resumed(api):
    """partial 续做拦截：已认领热点候选释放认领标 routed_to，不续建。"""
    db = api["db"]
    await db.set_setting("auto_create_from_topics", True)
    await db.set_setting("auto_create_max_per_run", 5)
    for kind in ("short", "long"):
        cand = await _toutiao_candidate(db, "short_story_material",
                                        "短故事素材")
        await db.col("topic_candidates").update_one(
            {"_id": cand["_id"]},
            {"$set": {"auto_create_claimed_at": now(),
                      "auto_created_kind": kind,
                      "auto_create_error": "旧分流误认领后失败"}})
        assert await maybe_auto_create(db, [cand["_id"]]) == []
        doc = await db.col("topic_candidates").find_one({"_id": cand["_id"]})
        assert doc["routed_to"] == "toutiao"
        assert "auto_create_claimed_at" not in doc
        assert "auto_created_kind" not in doc
        assert "auto_create_error" not in doc
    assert await db.col("short_stories").count_documents({}) == 0
    assert await db.col("projects").count_documents({}) == 0


async def test_auto_create_cap_strict(api):
    """每轮上限严格生效：默认不批量，头条分流不占创建名额。"""
    db = api["db"]
    await db.set_setting("auto_create_from_topics", True)
    await db.set_setting("auto_create_max_per_run", 1)
    await _toutiao_candidate(db, "micro_opinion", "微头条观点", score=99)
    await _candidate(db, score=95, expandability=85, title="长篇一")
    await _candidate(db, score=94, expandability=85, title="长篇二")
    created = await maybe_auto_create(db)
    assert len(created) == 1
    assert await db.col("projects").count_documents({}) == 1


async def test_cleanup_miscreated_toutiao_stories(api):
    db, client, base = api["db"], api["client"], api["api"]
    cand = await _toutiao_candidate(db, "micro_opinion", "微头条观点")
    stories = []
    for i, sub in enumerate(["not_submitted", "not_submitted", "submitted"]):
        sid = new_id("story_")
        stories.append(sid)
        await db.col("short_stories").insert_one({
            "_id": sid, "title": f"【微头条观点】热点{i}", "status": "generating",
            "submission_status": sub, "source": "topic_candidate",
            "topic_candidate_id": cand["_id"],
            "created_at": now(), "updated_at": now()})
    await db.col("short_stories").insert_one({
        "_id": "story_manual", "title": "手工短故事", "status": "draft",
        "submission_status": "not_submitted", "source": "manual",
        "created_at": now(), "updated_at": now()})
    # 清单只含未投稿误建稿
    got = data(await client.get(base + "/short-stories/auto-created-toutiao"))
    assert {i["id"] for i in got["items"]} == {stories[0], stories[1]}
    # 未确认不清理
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": [stories[0]],
                                "action": "delete", "confirm": False})
    assert r.status_code == 400
    # 批量删除一篇、归档一篇；已投稿与手工稿不在清单内被跳过
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": [stories[0], stories[2],
                                              "story_manual"],
                                "action": "delete", "confirm": True})
    assert data(r)["done"] == [stories[0]]
    assert set(data(r)["skipped"]) == {stories[2], "story_manual"}
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": [stories[1]],
                                "action": "archive", "confirm": True})
    assert data(r)["done"] == [stories[1]]
    archived = await db.col("short_stories").find_one({"_id": stories[1]})
    assert archived["status"] == "archived"
    # 归档默认不进列表
    listed = data(await client.get(base + "/short-stories"))
    ids = {i["id"] for i in listed["items"]}
    assert stories[1] not in ids and "story_manual" in ids


async def test_migrate_miscreated_to_toutiao(api):
    """存量误建迁移：建头条作品+原稿归档不删+候选解除+幂等+已投稿不迁。"""
    db, client, base = api["db"], api["client"], api["api"]
    micro_cand = await _toutiao_candidate(db, "micro_opinion", "微头条观点")
    material_cand = await _toutiao_candidate(db, "short_story_material",
                                             "短故事素材")
    stories = {}
    specs = [
        # (key, title, status, submission, candidate, content, synopsis)
        ("micro", "【微头条观点】小米SU7进了短故事列表", "eliminated",
         "not_submitted", micro_cand, "观点正文：先看清这三点。", ""),
        ("material", "【短故事素材】金正恩", "failed",
         "not_submitted", material_cand, "", "热点梗概：围绕事件做解读。"),
        ("submitted", "【微头条观点】已投稿热点", "ready",
         "submitted", None, "已投稿正文", ""),
        ("prefix_only", "【短故事素材】小米SU7", "eliminated",
         "not_submitted", None, "无候选关联的误建正文", ""),
    ]
    for key, title, status, sub, cand, content, synopsis in specs:
        sid = new_id("story_")
        stories[key] = sid
        await db.col("short_stories").insert_one({
            "_id": sid, "title": title, "status": status,
            "submission_status": sub, "source": "auto_create",
            "topic_candidate_id": cand["_id"] if cand else None,
            "topic_snapshot": ({"candidate_id": cand["_id"],
                                "source": "头条热点", "title": title}
                               if cand else None),
            "content": content, "synopsis": synopsis, "premise": synopsis,
            "genre": "科技", "created_at": now(), "updated_at": now()})
        if cand:
            await db.col("topic_candidates").update_one(
                {"_id": cand["_id"]}, {"$set": {"short_story_id": sid}})
    # 清单含已淘汰/失败未投稿稿，不含已投稿
    got = data(await client.get(base + "/short-stories/auto-created-toutiao"))
    assert {i["id"] for i in got["items"]} == {
        stories["micro"], stories["material"], stories["prefix_only"]}
    ids = [stories["micro"], stories["material"], stories["prefix_only"],
           stories["submitted"]]
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": ids,
                                "action": "migrate_toutiao", "confirm": True})
    assert r.status_code == 200, r.text
    res = data(r)
    assert set(res["done"]) == set(ids[:3])
    assert res["skipped"] == [stories["submitted"]]
    assert {m["story_id"] for m in res["migrated"]} == set(ids[:3])
    works = {w["migrated_from_story_id"]: w async for w in
             db.col("toutiao_works").find({})}
    assert set(works) == set(ids[:3])  # 已投稿不迁、无多建
    micro_work = works[stories["micro"]]
    assert micro_work["work_type"] == "micro"  # 微头条观点→微头条
    assert micro_work["title"] == "小米SU7进了短故事列表"  # 去前缀
    assert micro_work["event_title"] == "小米SU7进了短故事列表"
    assert micro_work["status"] == "ready"
    assert "观点正文" in micro_work["package"]["body"]
    assert micro_work["package"]["titles"]
    assert "短故事误建迁移" in micro_work["package"]["source_note"]
    material_work = works[stories["material"]]
    assert material_work["work_type"] == "article"  # 其余→文章
    assert material_work["title"] == "金正恩"
    assert "热点梗概" in material_work["package"]["body"]  # 无正文用梗概
    assert works[stories["prefix_only"]]["work_type"] == "article"
    # 原稿归档不删
    for key in ("micro", "material", "prefix_only"):
        doc = await db.col("short_stories").find_one({"_id": stories[key]})
        assert doc is not None and doc["status"] == "archived"
    submitted = await db.col("short_stories").find_one(
        {"_id": stories["submitted"]})
    assert submitted["status"] == "ready"
    # 候选解除短故事关联并标 routed_to=toutiao
    for cand in (micro_cand, material_cand):
        doc = await db.col("topic_candidates").find_one({"_id": cand["_id"]})
        assert "short_story_id" not in doc
        assert doc["routed_to"] == "toutiao"
    # 幂等：重复迁移不重复建作品
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": ids[:3],
                                "action": "migrate_toutiao", "confirm": True})
    assert set(data(r)["done"]) == set(ids[:3])
    assert await db.col("toutiao_works").count_documents({}) == 3
    # 迁移后清单清空（原稿已归档）
    got = data(await client.get(base + "/short-stories/auto-created-toutiao"))
    assert got["items"] == []


async def test_adopt_hotspot_candidate_blocked(api):
    """选题池手动采用热点候选建长篇同样硬拦。"""
    db, client, base = api["db"], api["client"], api["api"]
    cand = await _toutiao_candidate(db, "long_novel_topic", "长篇题材")
    r = await client.post(base + f"/topics/{cand['_id']}/adopt", json={})
    assert r.status_code == 400, r.text
    assert "头条模块" in r.json()["detail"]
    assert await db.col("projects").count_documents({}) == 0
