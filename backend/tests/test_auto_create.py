"""自动选题并创作：配置保存、开关开/关、费用上限、前后端配置项全量对齐。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.auto_create import maybe_auto_create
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
