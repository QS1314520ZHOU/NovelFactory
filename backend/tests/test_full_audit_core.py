"""全仓审计核心可靠性 P0/P1 回归：恢复/入队并发/认领/毒任务/发布包/预算等。

只用 novel_factory_test（conftest 保证），不接触正式库。
"""
from __future__ import annotations

import asyncio
import math
from pathlib import Path

import pytest
from pymongo.errors import DuplicateKeyError

from app import config
from app.agents import adopt_topic, plan_novel
from app.auto_create import maybe_auto_create
from app.db import acquire_maintenance, backup_database, release_maintenance, restore_database
from app.production import enqueue_task, maybe_auto_continue, select_best_candidate
from app.utils import new_id, now
from app.worker import Worker
from helpers import create_project, data, planned_project

pytestmark = pytest.mark.anyio


def _task(pid, n=1, **kw):
    doc = {"_id": new_id("task_"), "project_id": pid,
           "task_type": "write_chapter", "status": "PENDING", "priority": 5,
           "payload": {"chapter_number": n}, "checkpoint": {}, "attempts": 0,
           "max_attempts": 3, "paused": False, "cancel_requested": False,
           "locked_by": None, "execution_token": None,
           "lease_expires_at": None, "created_at": now(), "updated_at": now()}
    doc.update(kw)
    return doc


async def _candidate(db, title="候选", score=90, status="candidate", batch=None):
    doc = {"_id": new_id("topic_"), "batch_id": batch or new_id("batch_"),
           "project_id": None, "title": title, "genre": "玄幻",
           "premise": "简介", "core_conflict": "冲突", "protagonist": "主角",
           "hook": "钩子", "originality_notes": "", "target_audience": "男频",
           "scores": {"expandability": 80}, "total_score": score,
           "status": status, "created_at": now(), "updated_at": now()}
    await db.col("topic_candidates").insert_one(doc)
    return doc


# ---------- 入队并发 / 存量重复 / 活跃唯一 ----------
async def test_concurrent_enqueue_same_chapter_one_task(api):
    db = api["db"]
    results = await asyncio.gather(*[
        enqueue_task(db, "proj_conc", "write_chapter", {"chapter_number": 1})
        for _ in range(5)])
    assert len({t["_id"] for t, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1
    assert await db.col("agent_tasks").count_documents(
        {"project_id": "proj_conc"}) == 1


async def test_stock_duplicates_deduped_before_index(api):
    db = api["db"]
    await db.db["agent_tasks"].drop_index("uq_task_active_chapter")
    await db.db["score_guard_events"].drop_index("uq_score_guard_active")
    await db.col("agent_tasks").insert_many(
        [_task("proj_dup"), _task("proj_dup")])
    for _ in range(2):
        await db.col("score_guard_events").insert_one({
            "_id": new_id("guard_"), "project_id": "proj_dup",
            "trigger_key": new_id(), "status": "observing", "version": 1,
            "created_at": now(), "updated_at": now(), "history": []})
    await db.init_indexes()  # 不崩启动
    tasks = [t async for t in db.col("agent_tasks").find(
        {"project_id": "proj_dup"})]
    assert sorted(t["status"] for t in tasks) == ["FAILED", "PENDING"]
    events = [e async for e in db.col("score_guard_events").find(
        {"project_id": "proj_dup"})]
    assert sorted(e["status"] for e in events) == ["observing", "resolved"]
    cursor = await db.db["agent_tasks"].list_indexes()
    names = {i["name"] async for i in cursor}
    assert "uq_task_active_chapter" in names


async def test_score_guard_active_unique(api):
    db = api["db"]
    await db.col("score_guard_events").insert_one({
        "_id": new_id("guard_"), "project_id": "p1", "trigger_key": "a",
        "status": "observing", "created_at": now()})
    with pytest.raises(DuplicateKeyError):
        await db.col("score_guard_events").insert_one({
            "_id": new_id("guard_"), "project_id": "p1", "trigger_key": "b",
            "status": "observing", "created_at": now()})


# ---------- 恢复 rename 失败 / 维护锁 ----------
async def test_restore_rename_failure_keeps_formal_collection(api, tmp_path, monkeypatch):
    db = api["db"]
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path)
    await db.col("projects").insert_one(
        {"_id": "proj_keep", "name": "正式项目", "status": "writing"})
    out = await backup_database(db, keep=2)
    from pymongo.asynchronous.collection import AsyncCollection
    orig_rename = AsyncCollection.rename

    async def flaky_rename(self, new_name, **kw):
        if self.name == "__restore_projects":
            raise RuntimeError("模拟 rename 失败")
        return await orig_rename(self, new_name, **kw)

    monkeypatch.setattr(AsyncCollection, "rename", flaky_rename)
    with pytest.raises(RuntimeError, match="模拟 rename"):
        await restore_database(db, Path(out["file"]))
    monkeypatch.setattr(AsyncCollection, "rename", orig_rename)
    doc = await db.col("projects").find_one({"_id": "proj_keep"})
    assert doc and doc["name"] == "正式项目"  # 正式集合不消失
    names = await db.db.list_collection_names()
    assert "projects" in names


async def test_maintenance_lock_blocks_enqueue_and_claim(api):
    db = api["db"]
    owner = await acquire_maintenance(db, "restore", block_writes=True)
    try:
        with pytest.raises(RuntimeError, match="维护"):
            await acquire_maintenance(db, "backup")
        with pytest.raises(ValueError, match="恢复维护"):
            await enqueue_task(db, "proj_m", "write_chapter",
                               {"chapter_number": 1})
        assert await Worker(db).claim_one() is None
    finally:
        await release_maintenance(db, owner)
    task, created = await enqueue_task(db, "proj_m", "write_chapter",
                                       {"chapter_number": 1})
    assert created


# ---------- adopt / plan 并发 ----------
async def test_concurrent_adopt_one_project_no_regress(api):
    db = api["db"]
    cand = await _candidate(db, title="并发采用")
    projects = await asyncio.gather(*[
        adopt_topic(db, cand["_id"]) for _ in range(3)])
    assert len({p["_id"] for p in projects}) == 1
    assert await db.col("projects").count_documents({}) == 1
    pid = projects[0]["_id"]
    await db.col("projects").update_one(
        {"_id": pid}, {"$set": {"status": "writing", "name": "人工改名"}})
    again = await adopt_topic(db, cand["_id"])
    assert again["status"] == "writing" and again["name"] == "人工改名"


async def test_plan_claim_blocks_concurrent_plan(api):
    db = api["db"]
    p = await create_project(api, "策划锁")
    await db.col("projects").update_one(
        {"_id": p["id"]},
        {"$set": {"plan_claim": {"token": "x", "task_id": "other",
                                 "at": now()}}})
    with pytest.raises(ValueError, match="策划正在进行"):
        await plan_novel(db, p["id"], task_id="mine")


# ---------- 状态日志失败不误报 / 毒任务 / 领取继续 ----------
async def test_transition_log_failure_not_misreported(api, monkeypatch):
    db = api["db"]
    task = _task("proj_log")
    await db.col("agent_tasks").insert_one(task)
    from pymongo.asynchronous.collection import AsyncCollection
    orig_insert = AsyncCollection.insert_one

    async def flaky_insert(self, doc, **kw):
        if self.name == "task_logs":
            raise RuntimeError("日志写失败")
        return await orig_insert(self, doc, **kw)

    monkeypatch.setattr(AsyncCollection, "insert_one", flaky_insert)
    ok = await db.transition_task(task, "FAILED", "测试",
                                  expect={"status": "PENDING"})
    assert ok is True
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    assert fresh["status"] == "FAILED"


async def test_poison_and_overlimit_tasks_skipped(api):
    db = api["db"]
    poison = _task("proj_poison", 1, attempts=None, priority=9)
    over = _task("proj_over", 1, attempts=3, max_attempts=3, priority=8)
    good = _task("proj_good", 1, priority=1)
    await db.col("agent_tasks").insert_many([poison, over, good])
    claimed = await Worker(db, worker_id="w-test").claim_one()
    assert claimed and claimed["_id"] == good["_id"]
    for tid in (poison["_id"], over["_id"]):
        doc = await db.col("agent_tasks").find_one({"_id": tid})
        assert doc["status"] == "FAILED"


# ---------- 自动续写不清除用户暂停 ----------
async def test_auto_continue_keeps_user_pause(api):
    db = api["db"]
    p = await create_project(api, "续写暂停")
    pid = p["id"]
    await db.col("projects").update_one(
        {"_id": pid}, {"$set": {"auto_continue": True,
                                "auto_continue_max_chapters": 10,
                                "auto_continue_count": 0,
                                "target_chapters": 200}})
    active = _task(pid, 2, paused=True)
    await db.col("agent_tasks").insert_one(active)
    result = await maybe_auto_continue(db, pid, 1)
    assert result["_id"] == active["_id"]
    fresh = await db.col("agent_tasks").find_one({"_id": active["_id"]})
    assert fresh["paused"] is True


# ---------- checkpoint 残缺自愈 ----------
async def test_checkpoint_missing_content_heals_from_version(api):
    db = api["db"]
    p = await planned_project(api, "断点自愈")
    pid = p["id"]
    from helpers import produce_and_wait
    await produce_and_wait(api, pid, chapter_number=1)
    chapter = await db.col("chapters").find_one(
        {"project_id": pid, "chapter_number": 1})
    assert chapter["content"]
    await db.col("chapters").update_one(
        {"_id": chapter["_id"]}, {"$set": {"status": "REVIEWING"}})
    task, _ = await enqueue_task(db, pid, "write_chapter",
                                 {"chapter_number": 1},
                                 idempotency_key="heal-test")
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]},
        {"$set": {"checkpoint": {"stage": "memory", "round": "脏",
                                 "rework_count": None}}})
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]},
        {"$set": {"status": "RUNNING", "locked_by": "w-heal",
                  "execution_token": "tok-heal"}})
    task = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    await Worker(db, worker_id="w-heal").execute(task)
    fresh_ch = await db.col("chapters").find_one({"_id": chapter["_id"]})
    assert fresh_ch["status"] in ("ARCHIVED", "PUBLISH_PENDING")
    assert fresh_ch["content"]


# ---------- auto_create 脏评分 / 部分成功续做 ----------
async def test_auto_create_dirty_score_and_partial_resume(api):
    db = api["db"]
    await db.set_setting("auto_create_from_topics", True)
    await _candidate(db, title="脏分候选", score="999")
    assert await maybe_auto_create(db) == []
    assert await db.col("projects").count_documents({}) == 0
    # 部分成功：项目已建、候选已 adopted、入队失败留 error -> 续做补入队
    cand = await _candidate(db, title="部分成功", score=95)
    project = await adopt_topic(db, cand["_id"])
    await db.col("topic_candidates").update_one(
        {"_id": cand["_id"]},
        {"$set": {"auto_create_claimed_at": now(),
                  "auto_created_kind": "long",
                  "auto_create_error": "入队失败模拟"}})
    created = await maybe_auto_create(db)
    assert len(created) == 1 and created[0]["project_id"] == project["_id"]
    assert await db.col("agent_tasks").count_documents(
        {"project_id": project["_id"], "task_type": "plan_novel"}) == 1
    assert await db.col("projects").count_documents({}) == 1


# ---------- topics select 不覆盖 adopted ----------
async def test_select_does_not_overwrite_adopted(api):
    db = api["db"]
    batch = new_id("batch_")
    adopted = await _candidate(db, title="已采用", score=99,
                               status="adopted", batch=batch)
    await db.col("topic_candidates").update_one(
        {"_id": adopted["_id"]}, {"$set": {"project_id": "proj_x"}})
    for i in range(4):
        await _candidate(db, title=f"候选{i}", score=90 - i, batch=batch)
    from app.routers.topics import SelectIn, select_shortlist
    await select_shortlist(SelectIn(batch_id=batch), db)
    fresh = await db.col("topic_candidates").find_one({"_id": adopted["_id"]})
    assert fresh["status"] == "adopted" and fresh["project_id"] == "proj_x"


# ---------- 删项目竞态/级联 ----------
async def test_delete_project_cascade_and_deleting_blocks(api, tmp_path, monkeypatch):
    db, client, base = api["db"], api["client"], api["api"]
    p = await create_project(api, "待删项目")
    pid = p["id"]
    await db.col("ops_reports").insert_one(
        {"_id": new_id("ops_"), "project_id": pid, "created_at": now()})
    await db.col("performance_snapshots").insert_one(
        {"_id": new_id("snap_"), "work_id": pid, "work_type": "long",
         "date": "2026-01-01", "created_at": now()})
    monkeypatch.setattr(config, "PACKAGE_DIR", tmp_path / "packages")
    pkg = tmp_path / "packages" / pid
    pkg.mkdir(parents=True)
    (pkg / "a.txt").write_text("x", encoding="utf-8")
    # deleting 标记期间入队被拒
    await db.col("projects").update_one(
        {"_id": pid}, {"$set": {"status": "deleting"}})
    with pytest.raises(ValueError, match="正在删除"):
        await enqueue_task(db, pid, "write_chapter", {"chapter_number": 1})
    await db.col("projects").update_one(
        {"_id": pid}, {"$set": {"status": "draft"}})
    r = await client.delete(base + f"/projects/{pid}")
    assert r.status_code == 200, r.text
    assert await db.col("projects").find_one({"_id": pid}) is None
    assert await db.col("ops_reports").count_documents(
        {"project_id": pid}) == 0
    assert await db.col("performance_snapshots").count_documents(
        {"work_id": pid}) == 0
    assert not pkg.exists()


# ---------- resume 预算窗口 ----------
async def test_resume_opens_new_budget_window(api):
    db, client, base = api["db"], api["client"], api["api"]
    task = _task("proj_resume", status="FAILED", attempts=3,
                 error="调用上限")
    await db.col("agent_tasks").insert_one(task)
    r = await client.post(base + f"/tasks/{task['_id']}/resume")
    assert r.status_code == 200, r.text
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    assert fresh["status"] == "PENDING"
    assert fresh.get("call_budget_started_at") is not None


# ---------- LLM 原子预留 / probe 限流 / NaN 选优 ----------
async def test_llm_reserve_atomic_and_window(api):
    db = api["db"]
    from app.llm import _reserve_call
    task = _task("proj_llm")
    await db.col("agent_tasks").insert_one(task)
    results = await asyncio.gather(*[
        _reserve_call(task["_id"], 3, db) for _ in range(10)])
    assert sum(1 for r in results if r) == 3
    # 新预算窗口后可再预留
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"call_budget_started_at": now()}})
    assert await _reserve_call(task["_id"], 3, db) is True


async def test_probe_health_rate_limited(api):
    db = api["db"]
    from app.llm import health_check, probe_model
    cfg = await db.col("model_configs").find_one({"_id": db.primary_id})
    first = await probe_model(db, cfg)
    assert first["reachable"] is True
    second = await probe_model(db, cfg)
    assert second.get("rate_limited") is True
    h1 = await health_check(db, cfg)
    assert h1["healthy"] is True
    h2 = await health_check(db, cfg)
    assert h2.get("rate_limited") is True


def test_select_best_nan_not_chosen():
    cands = [
        {"version_number": 1, "total": float("nan"),
         "selection_score": float("nan"), "critical_count": 0},
        {"version_number": 2, "total": 80, "critical_count": 0},
        {"version_number": 3, "total": float("inf"), "critical_count": 0},
    ]
    assert select_best_candidate(cands)["version_number"] == 2
    assert math.isnan(cands[0]["total"])


# ---------- 发布包写失败旧包保留 ----------
async def test_publish_write_failure_keeps_old_package(api, monkeypatch):
    db = api["db"]
    from app import publishing
    p = await create_project(api, "发布旧包", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    cid, comp_id = new_id("chap_"), new_id("comp_")
    await db.col("compliance_checks").insert_one({
        "_id": comp_id, "project_id": pid, "chapter_id": cid, "passed": True,
        "version_number": 1, "created_at": now()})
    await db.col("reviews").insert_one({
        "_id": new_id("rev_"), "project_id": pid, "chapter_id": cid,
        "chapter_number": 1, "passed": True, "version_number": 1,
        "total": 90, "issues": [], "typo_unresolved": [],
        "created_at": now()})
    await db.col("originality_checks").insert_one({
        "_id": new_id("orig_"), "project_id": pid, "chapter_id": cid,
        "chapter_number": 1, "passed": True, "version_number": 1,
        "risk_level": "低", "issues": [], "created_at": now()})
    content = "\n\n".join(f"段{i}" + chr(0x4e00 + i) * 400 for i in range(6))
    await db.col("chapters").insert_one({
        "_id": cid, "project_id": pid, "chapter_number": 1, "title": "标题一",
        "content": content, "word_count": 2400, "status": "ARCHIVED",
        "version_count": 1, "compliance_check_id": comp_id,
        "created_at": now(), "updated_at": now()})
    job = await publishing.prepare_publish_job(db, pid)
    pkg = Path(job["package_path"])
    old_manifest = (pkg / "manifest.json").read_text(encoding="utf-8")
    # 改内容使指纹变化，再模拟写包失败：旧包必须保留
    await db.col("chapters").update_one(
        {"_id": cid}, {"$set": {"content": content + "\n\n新增段落" + "新" * 100}})

    def boom(*a, **kw):
        raise OSError("模拟写包失败")

    monkeypatch.setattr(publishing, "write_text_lf", boom)
    with pytest.raises(OSError, match="模拟写包"):
        await publishing.prepare_publish_job(db, pid)
    assert (pkg / "manifest.json").read_text(encoding="utf-8") == old_manifest


# ---------- market 取消释放 ----------
async def test_market_cancel_releases_active_key(api):
    db = api["db"]
    from app.market_auto import run_market_research

    async def hanging_fetcher(url):
        await asyncio.sleep(60)
        return "", url

    task = asyncio.create_task(run_market_research(
        db, fetcher=hanging_fetcher, source_delay_seconds=0))
    await asyncio.sleep(1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    run = await db.col("market_research_runs").find_one(
        {}, sort=[("started_at", -1)])
    assert run["status"] == "failed"
    assert "active_key" not in run
