"""全面检查回归测试：状态机断裂、fencing、纯文本边界、Anthropic 截断、
调用上限并发、GET 副作用守卫、URL 凭据、回填守卫、发布半成品补齐等。
全部运行在 novel_factory_test + 本地 mock 模型上。
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from app.agents import _strip_overlap, parse_plain_chapter
from app.checks import normalize_severity
from app.context import context_as_prompt
from app.llm import CallLimitExceeded, _finish_reason, call_llm
from app.main import app
from app.netguard import sanitize_url_for_log, validate_model_base_url, validate_public_url
from app.production import _backfill_shingle_hashes, enqueue_task, produce_chapter
from app.publishing import add_chapter_to_publish_queue
from app.utils import new_id, now
from app.worker import Worker
from helpers import data, planned_project


# ---------- 纯文本边界 ----------
def test_parse_plain_chapter_edges():
    # 短开篇段不被吞为标题
    title, content = parse_plain_chapter("雨停了。\n\n正文开始。", "第1章")
    assert title == "第1章" and content.startswith("雨停了")
    # 围栏语言带连字符 / 前置解释
    title, content = parse_plain_chapter("好的：\n```plain-text\n标题：夜\n正文。\n```", "x")
    assert title == "夜" and content == "正文。"
    # 坏/截断/无 content JSON 拒绝当正文
    for bad in ('{"title":"x","content":"未闭合', '{"title":"x"}', '{"content":123}'):
        with pytest.raises(ValueError):
            parse_plain_chapter(bad, "x")
    # 续写模式不吞首段
    _, content = parse_plain_chapter("短句。\n\n续写第二段。", "t", allow_title=False)
    assert content.startswith("短句")
    # 续写去重最长重叠
    assert _strip_overlap("甲" * 30 + "重复片段" * 10, "重复片段" * 5 + "新" * 30) == "新" * 30


def test_anthropic_finish_reason_and_severity():
    assert _finish_reason({"stop_reason": "max_tokens"}) == "length"
    assert _finish_reason({"choices": [{"finish_reason": "stop"}]}) == "stop"
    assert normalize_severity("Major") == "major"
    assert normalize_severity("high") == "major"
    assert normalize_severity("未知") == "minor"


def test_context_budget_and_tail():
    ctx = {"project_name": "书", "chapter_number": 3, "bible": {"rules": ["规" * 2000]},
           "characters": [], "facts": [f"事实{i}" + "x" * 100 for i in range(30)],
           "previous_chapter_tail": "尾" * 2000,
           "chapter_plan": {"title": "计划题", "goal": "目标", "summary": "概要",
                            "ending_hook": "钩子"}}
    text = context_as_prompt(ctx)
    assert len(text) <= 9000
    assert "计划题" in text and "钩子" in text
    assert "事实29" in text, "最新事实应保尾保留"


# ---------- 安全 ----------
@pytest.mark.anyio
async def test_url_credentials_rejected():
    with pytest.raises(ValueError):
        await validate_public_url("https://user:pass@example.com/x")
    with pytest.raises(ValueError):
        validate_model_base_url("https://user:pass@api.example.com/v1")
    with pytest.raises(ValueError):
        validate_model_base_url("https://api.example.com/v1?key=abc")
    assert sanitize_url_for_log("https://u:p@h.com:8443/x?token=1") == "https://h.com:8443/x"


@pytest.mark.anyio
async def test_get_side_effect_requires_header(api):
    p = await planned_project(api, "导出守卫")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        r = await c.get(f"http://testserver/api/projects/{p['id']}/export")
        assert r.status_code == 403, "GET 导出有写盘副作用，无自定义头应拒绝"
        r = await c.get("http://testserver/docs")
        assert r.status_code == 200  # 未设令牌时本机可看


# ---------- worker 状态机 ----------
@pytest.mark.anyio
async def test_recover_approved_memory_stage_and_cancel(api):
    db = api["db"]
    worker = Worker(db, worker_id="w-recover")
    # memory 阶段崩溃：APPROVED + 租约过期应回收
    t, _ = await enqueue_task(db, "proj_x", "write_chapter", {"chapter_number": 1})
    await db.col("agent_tasks").update_one({"_id": t["_id"]}, {"$set": {
        "status": "APPROVED", "locked_by": "dead", "attempts": 1,
        "lease_expires_at": now() - timedelta(seconds=10),
        "checkpoint": {"stage": "memory"}}})
    assert await worker.recover_stale() == 1
    fresh = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    assert fresh["status"] == "PENDING"
    # lease=None + 无锁的活跃任务（停机残留）也回收
    await db.col("agent_tasks").update_one({"_id": t["_id"]}, {"$set": {
        "status": "RUNNING", "locked_by": None, "lease_expires_at": None}})
    assert await worker.recover_stale() == 1
    # cancel_requested 过期任务回收为 FAILED，不卡死
    await db.col("agent_tasks").update_one({"_id": t["_id"]}, {"$set": {
        "status": "RUNNING", "locked_by": "dead", "cancel_requested": True,
        "lease_expires_at": now() - timedelta(seconds=10)}})
    await worker.recover_stale()
    fresh = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    assert fresh["status"] == "FAILED" and fresh["error"] == "用户取消任务"


@pytest.mark.anyio
async def test_retry_executing_rejected_and_resume_failed(api):
    db, client, base = api["db"], api["client"], api["api"]
    t, _ = await enqueue_task(db, "proj_y", "write_chapter", {"chapter_number": 1})
    await db.col("agent_tasks").update_one({"_id": t["_id"]}, {"$set": {
        "status": "RUNNING", "paused": True, "locked_by": "w1",
        "lease_expires_at": now() + timedelta(seconds=300)}})
    r = await client.post(f"{base}/tasks/{t['_id']}/retry")
    assert r.status_code == 409, "执行中任务 retry 应拒绝，防重复执行"
    # resume FAILED（非取消原因）也应回 PENDING
    await db.col("agent_tasks").update_one({"_id": t["_id"]}, {"$set": {
        "status": "FAILED", "error": "模型故障", "locked_by": None,
        "lease_expires_at": None}})
    r = await client.post(f"{base}/tasks/{t['_id']}/resume")
    assert r.status_code == 200
    assert data(r)["status"] == "PENDING"


@pytest.mark.anyio
async def test_worker_stop_resets_task(api, monkeypatch):
    db = api["db"]
    worker = Worker(db, worker_id="w-stop")
    t, _ = await enqueue_task(db, "proj_z", "write_chapter", {"chapter_number": 1})
    claimed = await worker.claim_one()
    assert claimed and claimed["_id"] == t["_id"]

    async def hang(db_, task):
        await asyncio.sleep(60)

    monkeypatch.setattr("app.worker.production.produce_chapter", hang)
    fut = asyncio.create_task(worker.execute(claimed))
    worker._active.add(fut)
    await asyncio.sleep(0.2)
    await worker.stop()
    fresh = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    assert fresh["status"] == "PENDING", "停机后任务应回 PENDING 保留断点"
    assert fresh["locked_by"] is None


@pytest.mark.anyio
async def test_project_concurrency_counts_approved(api):
    db = api["db"]
    await db.set_setting("worker_concurrency", 4)
    await db.set_setting("project_concurrency", 1)
    t1, _ = await enqueue_task(db, "proj_same", "write_chapter", {"chapter_number": 1})
    t2, _ = await enqueue_task(db, "proj_same", "write_chapter", {"chapter_number": 2})
    await db.col("agent_tasks").update_one({"_id": t1["_id"]}, {"$set": {
        "status": "APPROVED", "locked_by": "w1",
        "lease_expires_at": now() + timedelta(seconds=300),
        "checkpoint": {"stage": "memory"}}})
    worker = Worker(db, worker_id="w2")
    assert await worker.claim_one() is None, "上一章 memory 未完成时同项目下一章不得领取"


# ---------- 数据层 ----------
@pytest.mark.anyio
async def test_backfill_guard_and_empty_sentinel(api):
    db = api["db"]
    ch_id = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": ch_id, "project_id": "p1", "chapter_number": 1, "status": "ARCHIVED",
        "content": "。" * 50, "created_at": now(), "updated_at": now()})
    assert await _backfill_shingle_hashes(db) == 1
    # 空哈希已标记，不再重复回填
    assert await _backfill_shingle_hashes(db) == 0
    doc = await db.col("chapters").find_one({"_id": ch_id})
    assert doc["shingle_backfilled"] is True


@pytest.mark.anyio
async def test_publish_queue_half_done_repair(api):
    db = api["db"]
    project = {"_id": "proj_pub", "name": "书"}
    ch_id = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": ch_id, "project_id": "proj_pub", "chapter_number": 1, "title": "题",
        "status": "ARCHIVED", "created_at": now(), "updated_at": now()})
    job = await add_chapter_to_publish_queue(db, project, ch_id)
    # 模拟崩溃半成品：删 record 后重入应补齐
    await db.col("publishing_records").delete_many({"job_id": job["_id"]})
    job2 = await add_chapter_to_publish_queue(db, project, ch_id)
    assert job2["_id"] == job["_id"]
    assert await db.col("publishing_records").count_documents(
        {"job_id": job["_id"]}) == 1


@pytest.mark.anyio
async def test_published_chapter_not_downgraded(api):
    p = await planned_project(api, "已发布保护")
    db = api["db"]
    ch_id = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": ch_id, "project_id": p["id"], "chapter_number": 1, "title": "题",
        "status": "PUBLISHED", "publish_status": "PUBLISHED", "content": "正文",
        "created_at": now(), "updated_at": now()})
    t, _ = await enqueue_task(db, p["id"], "write_chapter", {"chapter_number": 1})
    await db.col("agent_tasks").update_one({"_id": t["_id"]}, {"$set": {
        "checkpoint": {"stage": "archive", "current_content": "正文",
                       "current_title": "题", "current_version_number": 1,
                       "current_version_id": "ver_x", "memory": {}}}})
    task = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    result = await produce_chapter(db, task)
    assert result.get("skipped") is True
    ch = await db.col("chapters").find_one({"_id": ch_id})
    assert ch["status"] == "PUBLISHED"


# ---------- LLM 调用上限并发 ----------
@pytest.mark.anyio
async def test_call_limit_parallel(api):
    db = api["db"]
    await db.set_setting("max_llm_calls_per_task", 2)
    task_id = new_id("task_")
    msgs = [{"role": "user", "content": "hi"}]
    results = await asyncio.gather(*[
        call_llm(db, task_type="quality_review", agent="t", messages=msgs,
                 task_id=task_id) for _ in range(4)], return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    limited = [r for r in results if isinstance(r, CallLimitExceeded)]
    assert len(ok) == 2 and len(limited) == 2, f"并行不得超限：ok={len(ok)} limited={len(limited)}"


# ---------- 设置校验 ----------
@pytest.mark.anyio
async def test_settings_validation(api):
    client, base = api["client"], api["api"]
    for values in ({"originality_internal_threshold": 1.5},
                   {"word_count_min": 5000, "word_count_max": 1000},
                   {"max_llm_calls_per_task": 0},
                   {"backup_interval_minutes": 5}):
        r = await client.put(f"{base}/settings", json={"values": values})
        assert r.status_code == 400, f"{values} 应被拒绝，实际 {r.status_code}"
