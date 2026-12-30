"""P0/P1 修复回归测试：纯文本正文续写、worker 真并发、原创性候选比对、
安全（CORS/自定义头/令牌/SSRF）、断点幂等、并行审查、假配置变真、初筛降级。
全部运行在独立测试库 novel_factory_test 与本地模拟模型服务上。
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app import production
from app.agents import parse_plain_chapter
from app.checks import compliance_prefilter, detect_contradictions, quality_heuristics
from app.context import context_as_prompt
from app.llm import CallLimitExceeded, call_llm
from app.main import app
from app.production import _det_id, _originality_candidates, enqueue_task, produce_chapter
from app.utils import now, shingle_hashes
from app.worker import Worker
from helpers import chapter_by_number, data, planned_project, produce_and_wait
from mock_llm import STATE, clean_content


# ---------- P0-1 纯文本正文 ----------
def test_parse_plain_chapter_variants():
    title, content = parse_plain_chapter("标题：旧井灯火\n\n正文第一段。\n\n第二段。", "兜底")
    assert title == "旧井灯火" and content.startswith("正文第一段")
    # 兼容模型仍返回 JSON
    title, content = parse_plain_chapter('{"title": "JSON标题", "content": "JSON正文"}', "兜底")
    assert title == "JSON标题" and content == "JSON正文"
    # 无标题行时用兜底标题，正文完整保留
    title, content = parse_plain_chapter("直接就是正文，写了很长一段。", "第1章")
    assert title == "第1章" and "直接就是正文" in content


@pytest.mark.anyio
async def test_short_draft_continuation(api):
    """草稿字数不足时续写拼接，而不是整章重来。"""
    p = await planned_project(api, "续写测试")
    STATE.draft_queue = ["\n\n".join(clean_content(1).split("\n\n")[:6])]  # 约 400 字
    before = STATE.counts.get("chapter_draft", 0)
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["status"] == "PUBLISH_PENDING"
    assert ch["word_count"] >= 2000, f"续写后应达到字数下限，实际 {ch['word_count']}"
    assert STATE.counts.get("chapter_draft", 0) - before >= 2, "应发生至少一次续写调用"
    assert "shingle_hashes" not in ch, "哈希数组不应随接口下发"
    _doc = await api["db"].col("chapters").find_one({"_id": ch["id"]})
    assert _doc["shingle_hashes"], "归档时应预计算 shingle_hashes"


# ---------- P0-2 worker 真并发 ----------
@pytest.mark.anyio
async def test_worker_true_concurrency(api, monkeypatch):
    db = api["db"]
    await db.set_setting("worker_concurrency", 2)
    await db.set_setting("project_concurrency", 1)
    tasks = []
    for i in range(4):
        t, _ = await enqueue_task(db, f"proj_conc_{i}", "write_chapter", {"chapter_number": 1})
        tasks.append(t)
    state = {"cur": 0, "max": 0, "done": 0}

    async def fake_execute(self, task):
        state["cur"] += 1
        state["max"] = max(state["max"], state["cur"])
        await asyncio.sleep(0.3)
        state["cur"] -= 1
        state["done"] += 1
        await db.col("agent_tasks").update_one(
            {"_id": task["_id"]}, {"$set": {"status": "APPROVED", "locked_by": None,
                                           "lease_expires_at": None}})
        return {"ok": True}

    monkeypatch.setattr(Worker, "execute", fake_execute)
    worker = Worker(db, worker_id="conc-worker")
    worker.start()
    try:
        for _ in range(100):
            if state["done"] >= 4:
                break
            await asyncio.sleep(0.1)
    finally:
        await worker.stop()
    assert state["done"] == 4
    assert state["max"] == 2, f"worker_concurrency=2 应真并发 2 个，实际峰值 {state['max']}"


@pytest.mark.anyio
async def test_task_timeout_enforced(api, monkeypatch):
    db = api["db"]
    await db.set_setting("task_timeout_seconds", 1)

    async def slow_produce(db_, task):
        await asyncio.sleep(5)
        return {"ok": True}

    monkeypatch.setattr(production, "produce_chapter", slow_produce)
    t, _ = await enqueue_task(db, "proj_timeout", "write_chapter", {"chapter_number": 1})
    await db.col("agent_tasks").update_one(
        {"_id": t["_id"]}, {"$set": {"status": "RUNNING", "locked_by": "test-worker"}})
    worker = Worker(db, worker_id="test-worker")
    result = await worker.execute(await db.col("agent_tasks").find_one({"_id": t["_id"]}))
    assert result.get("failed") and "超时" in result["error"]
    fresh = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    assert fresh["status"] == "FAILED" and fresh["locked_by"] is None


# ---------- P0-3 原创性候选比对 + 懒回填 ----------
@pytest.mark.anyio
async def test_originality_candidates_and_backfill(api):
    db = api["db"]
    await db.col("chapters").insert_many([
        {"_id": "chap_old_same", "project_id": "proj_other", "chapter_number": 1,
         "title": "旧章", "content": clean_content(1), "status": "ARCHIVED"},
        {"_id": "chap_old_diff", "project_id": "proj_other", "chapter_number": 2,
         "title": "无关章", "content": "".join(chr(0x5000 + i) for i in range(800)),
         "status": "ARCHIVED"},
    ])
    own, other = await _originality_candidates(db, "proj_mine", 1, shingle_hashes(clean_content(1)))
    assert own == []
    assert [d["chapter_id"] for d in other] == ["chap_old_same"], "只应取有片段重合的候选"
    assert "content" not in other[0]
    backfilled = await db.col("chapters").find_one({"_id": "chap_old_diff"})
    assert backfilled["shingle_hashes"], "存量章节应被懒回填哈希"


# ---------- P0-4 安全 ----------
@pytest.mark.anyio
async def test_api_guard_headers_origin_token(api, monkeypatch):
    base = api["api"]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as raw:
        # 写请求无自定义头 -> 403
        r = await raw.post(base + "/projects", json={"name": "跨站测试"})
        assert r.status_code == 403
        # 恶意 Origin -> 403（即使带自定义头）
        r = await raw.post(base + "/projects", json={"name": "跨站测试"},
                           headers={"X-NovelFactory-Client": "web",
                                    "Origin": "https://evil.example.com"})
        assert r.status_code == 403
        # 白名单 Origin + 自定义头 -> 放行
        r = await raw.post(base + "/projects", json={"name": "白名单测试"},
                           headers={"X-NovelFactory-Client": "web",
                                    "Origin": "http://127.0.0.1:5173"})
        assert r.status_code == 200
        # 令牌：设置后无令牌 401、带令牌 200
        monkeypatch.setenv("NF_API_TOKEN", "test-token-123")
        r = await raw.get(base + "/health")
        assert r.status_code == 401
        r = await raw.get(base + "/health", headers={"X-API-Token": "test-token-123"})
        assert r.status_code == 200
        r = await raw.get(base + "/health", headers={"X-API-Token": "wrong"})
        assert r.status_code == 401


@pytest.mark.anyio
async def test_ssrf_and_model_url_guard(api):
    client, base = api["client"], api["api"]
    for url in ("http://127.0.0.1:9/secret", "http://192.168.1.1/admin",
                "http://169.254.169.254/latest/meta-data"):
        r = await client.post(base + "/market/collect", json={"url": url})
        assert r.status_code == 403, f"{url} 应被 SSRF 防护拒绝，实际 {r.status_code}"
    # 模型 base_url：非回环私网拒绝，回环允许
    r = await client.post(base + "/models", json={
        "name": "私网模型", "base_url": "http://192.168.1.10:8000/v1",
        "model_name": "m", "api_key": "sk-test-123456"})
    assert r.status_code == 400 and "私网" in r.json()["detail"]
    ok = data(await client.post(base + "/models", json={
        "name": "回环模型", "base_url": "http://127.0.0.1:11434/v1",
        "model_name": "m", "api_key": "sk-test-123456"}))
    assert ok["name"] == "回环模型"
    data(await client.delete(base + f"/models/{ok['id']}"))


# ---------- P1-5 断点幂等 ----------
@pytest.mark.anyio
async def test_archive_resume_and_memory_reentry(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "断点幂等测试")
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["status"] == "PUBLISH_PENDING"
    task = await db.col("agent_tasks").find_one(
        {"project_id": p["id"], "task_type": "write_chapter"})
    events_before = await db.col("story_events").count_documents({"project_id": p["id"]})
    mems_before = await db.col("story_memories").count_documents({"project_id": p["id"]})
    char_before = await db.col("characters").find_one({"project_id": p["id"], "name": "林砚"})
    bible_before = await db.col("story_bibles").find_one({"project_id": p["id"]})

    # 模拟 memory 阶段中途崩溃后重入：checkpoint 回到 memory，章节回到 REVIEWING
    checkpoint = dict(task["checkpoint"])
    checkpoint["stage"] = "memory"
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"status": "RUNNING", "checkpoint": checkpoint,
                                        "locked_by": "test-worker"}})
    await db.col("chapters").update_one({"_id": ch["id"]}, {"$set": {"status": "REVIEWING"}})
    fresh_task = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    result = await produce_chapter(db, fresh_task)
    assert result.get("chapter_id") == ch["id"]
    assert await db.col("story_events").count_documents({"project_id": p["id"]}) == events_before, \
        "memory 重入不应重复插事件"
    assert await db.col("story_memories").count_documents({"project_id": p["id"]}) == mems_before, \
        "memory 重入不应重复落记忆"
    char_after = await db.col("characters").find_one({"project_id": p["id"], "name": "林砚"})
    assert char_after["version"] == char_before["version"], "人物版本不应重复递增"
    bible_after = await db.col("story_bibles").find_one({"project_id": p["id"]})
    assert len(bible_after.get("facts") or []) == len(bible_before.get("facts") or []), \
        "facts 不应重复追加"
    ch_after = await chapter_by_number(api, p["id"], 1)
    assert ch_after["status"] == "PUBLISH_PENDING"

    # 模拟 archive 阶段恢复（旧代码 mem_version 未定义会 NameError）
    checkpoint = dict((await db.col("agent_tasks").find_one({"_id": task["_id"]}))["checkpoint"])
    checkpoint["stage"] = "archive"
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"status": "RUNNING", "checkpoint": checkpoint}})
    await db.col("chapters").update_one({"_id": ch["id"]}, {"$set": {"status": "ARCHIVED"}})
    fresh_task = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    result = await produce_chapter(db, fresh_task)
    assert result.get("chapter_id") == ch["id"]
    assert (await chapter_by_number(api, p["id"], 1))["status"] == "PUBLISH_PENDING"


@pytest.mark.anyio
async def test_draft_version_crash_reuse(api):
    """版本已落库、checkpoint 未保存就崩溃：重跑复用已落版本，不撞唯一索引。"""
    db = api["db"]
    p = await planned_project(api, "草稿崩溃测试")
    chapter_id = _det_id("chap_", p["id"], 1)
    pre_content = clean_content(5)
    await db.col("chapter_versions").insert_one({
        "_id": _det_id("ver_", chapter_id, 1), "chapter_id": chapter_id,
        "project_id": p["id"], "chapter_number": 1, "version_number": 1,
        "title": "第1章 旧井灯火", "content": pre_content,
        "word_count": len(pre_content), "source": "draft", "task_id": None,
        "created_at": now(), "created_by": "writer_agent"})
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["status"] == "PUBLISH_PENDING"
    assert ch["version_count"] == 1 and len(ch["versions"]) == 1
    assert ch["content"] == pre_content, "应复用崩溃前已落的版本正文"


# ---------- P1-6 上下文预算 / 并行审查 ----------
def test_context_plan_survives_long_characters_and_facts():
    ctx = {
        "project_name": "测试书", "chapter_number": 3, "style_guide": "冷峻",
        "total_outline": "大纲" * 1000,
        "bible": {"rules": [{"description": "规则" * 200}], "world_background": "背景" * 500},
        "characters": [{"name": f"人物{i}", "role": "配角", "location": "某地" * 20,
                        "condition": "正常", "goal": "目标" * 30, "personality": "性格" * 30,
                        "speech_style": "风格" * 20, "knowledge": ["秘密" * 30] * 6,
                        "last_updated_chapter": 2} for i in range(30)],
        "relations": [], "foreshadows": [],
        "facts": [f"事实{i}" + "细节" * 50 for i in range(25)],
        "recent_summaries": [], "previous_chapter_tail": "尾巴" * 450,
        "chapter_plan": {"title": "计划标题标记", "goal": "计划目标标记",
                         "summary": "计划概要标记"},
    }
    prompt = context_as_prompt(ctx)
    assert len(prompt) <= 9000
    assert "计划标题标记" in prompt and "计划目标标记" in prompt, "本章计划不应被截掉"
    assert "人物当前状态" in prompt
    slim = context_as_prompt(ctx, profile="slim")
    assert len(slim) < 2000 and "计划标题标记" in slim


@pytest.mark.anyio
async def test_parallel_review_leg_failure_keeps_other_results(api, monkeypatch):
    db = api["db"]
    p = await planned_project(api, "并行审查测试")

    async def boom(*args, **kwargs):
        raise RuntimeError("质量审查模型故障注入")

    monkeypatch.setattr(production, "quality_review_agent", boom)
    await produce_and_wait(api, p["id"], chapter_number=1)
    task = await db.col("agent_tasks").find_one(
        {"project_id": p["id"], "task_type": "write_chapter"})
    assert task["status"] == "FAILED" and "质量审查失败" in (task.get("error") or "")
    # 其他两路结果已落库，不因一路异常丢失
    assert await db.col("compliance_checks").count_documents({"project_id": p["id"]}) == 1
    assert await db.col("originality_checks").count_documents({"project_id": p["id"]}) == 1


# ---------- P1-7 假配置变真 ----------
@pytest.mark.anyio
async def test_max_llm_calls_per_task(api):
    db = api["db"]
    await db.set_setting("max_llm_calls_per_task", 1)
    msgs = [{"role": "user", "content": "请只回复：OK"}]
    res = await call_llm(db, task_type="chapter_draft", agent="writer", messages=msgs,
                         task_id="task_limit_test", max_tokens=32)
    assert res["content"]
    with pytest.raises(CallLimitExceeded):
        await call_llm(db, task_type="chapter_draft", agent="writer", messages=msgs,
                       task_id="task_limit_test", max_tokens=32)


def test_word_count_max_and_prefilter_downgrade():
    text = clean_content(1)
    heur = quality_heuristics(text, word_count_min=100, word_count_max=1000)
    assert any("不多于 1000" in i["evidence"] for i in heur["issues"])
    hits = compliance_prefilter("暗格里有一本写着制毒步骤的旧册子。")
    assert hits and all(h["severity"] == "minor" for h in hits)
    ctx = {"characters": [], "facts": ["第9天：旧井之约"]}
    # 非倒叙语境写更早天数报 major（二阶段审计：时间线矛盾阻断）；回忆/倒叙不误报
    issues = detect_contradictions("第1天清晨，他刚到镇上。", ctx)
    timeline = [i for i in issues if i["type"] == "时间线矛盾"]
    assert timeline and all(i["severity"] == "major" for i in timeline)
    flash = detect_contradictions("回忆起第1天刚到镇上的情形，他叹了口气。", ctx)
    assert not [i for i in flash if i["type"] == "时间线矛盾"]
