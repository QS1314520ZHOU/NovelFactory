"""存量去模板化批量润色 + 启动脚本自动重启/重建静态回归。

本机无 PowerShell，start.ps1 未在 Windows 实跑，只做静态断言。
"""
from pathlib import Path

import pytest

from app import detemplate
from app.production import TaskPaused
from helpers import data

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[2]

CLICHE = ("清晨，他不禁心中一震，嘴角微微上扬，眼中闪过一丝精光。"
          "就在这时，她缓缓开口，淡淡地说道：“账目不对。”"
          "他深吸一口气，不由得点了点头。与此同时，空气仿佛凝固，"
          "全场寂静，鸦雀无声。话音刚落，众人心中一惊，瞳孔一缩。") * 26


def _chapters(n=3):
    return [{"_id": f"c{i}", "chapter_number": i, "title": f"第{i}章 查账",
             "content": CLICHE, "status": "PUBLISHED" if i == 1 else "ARCHIVED",
             "version_count": 1} for i in range(1, n + 1)]


def test_suggest_variants_optional_only_when_diagnosed():
    chapters = _chapters(83)
    # 无骨架/章首诊断：不分配任何结构（不强制轮换）
    assert detemplate.suggest_variants(chapters, {}) == {}
    diag = {"c1": {"categories": [{"category": "结构骨架同构"}]},
            "c2": {"categories": [{"category": "套话堆叠"}]}}
    out = detemplate.suggest_variants(chapters, diag)
    assert set(out) == {"c1"} and out["c1"]["optional"] is True
    assert len(out["c1"]["variant_suggestions"]) == 3


def test_select_scope_default_all_includes_published():
    chapters = _chapters(5)
    assert len(detemplate.select_scope(chapters, "all")) == 5
    assert len(detemplate.select_scope(chapters, "first3")) == 3
    assert len(detemplate.select_scope(chapters, "unpublished")) == 4


async def _seed(api):
    db = api["db"]
    pid = "proj_detemplate"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "测试书", "genre": "玄幻",
         "description": "x" * 30, "status": "active"})
    for c in _chapters(3):
        await db.col("chapters").insert_one({**c, "project_id": pid})
        await db.col("chapter_versions").insert_one(
            {"_id": f"ver_{c['_id']}_1", "chapter_id": c["_id"],
             "project_id": pid, "chapter_number": c["chapter_number"],
             "version_number": 1, "title": c["title"],
             "content": c["content"], "source": "draft"})
    return pid


async def test_detemplate_run_all_rounds_versions_and_replace(api):
    db = api["db"]
    pid = await _seed(api)
    est = await detemplate.estimate_detemplate(db, pid, "all", 2)
    assert est["chapter_count"] == 3 and est["published_count"] == 1
    assert est["priced"] and est["estimated_cost"] > 0
    task = await detemplate.start_detemplate(db, pid, "all", 2, 0)
    assert task["task_type"] == "detemplate_polish"
    # 重复启动复用活跃任务
    again = await detemplate.start_detemplate(db, pid, "all", 2, 0)
    assert again["_id"] == task["_id"]
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 3, result
    assert result["needs_platform_replace"] == [1]
    assert result["before"]["score"] is not None
    assert result["after"]["score"] is not None
    assert result["rounds_run"] >= 1
    ch1 = await db.col("chapters").find_one({"_id": "c1"})
    assert ch1["version_count"] >= 2
    assert ch1["platform_replace_pending"] is True
    assert ch1["content"] != CLICHE
    vers = [v async for v in db.col("chapter_versions").find(
        {"chapter_id": "c1"}).sort("version_number", 1)]
    assert any(v["source"] == "detemplate_polish" for v in vers)
    # 回滚到 v1
    rolled = await detemplate.rollback_chapter_version(db, "c1", 1)
    assert rolled["content"] == CLICHE and rolled["version_count"] == 1
    # 接口：预估/最新进度
    client, base = api["client"], api["api"]
    got = data(await client.post(
        base + f"/publishing/projects/{pid}/detemplate/estimate",
        json={"scope": "all", "max_rounds": 2, "cost_cap": 0}))
    assert got["chapter_count"] == 3
    latest = data(await client.get(
        base + f"/publishing/projects/{pid}/detemplate/latest"))
    assert latest["checkpoint"]["result"]["polished_count"] == 3


async def test_detemplate_pause_resume_and_cost_cap(api):
    db = api["db"]
    pid = await _seed(api)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"paused": True}})
    paused_task = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    with pytest.raises(TaskPaused):
        await detemplate.run_detemplate(db, paused_task)
    # 续跑：取消暂停后从断点跑完
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"paused": False}})
    resumed = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    result = await detemplate.run_detemplate(db, resumed)
    assert result["polished_count"] == 3
    # 费用上限极小：第一章后即停，不烧完整批
    task2 = await detemplate.start_detemplate(db, pid, "all", 1, 0.000001)
    result2 = await detemplate.run_detemplate(db, task2)
    assert result2["cost_capped"] is True
    assert result2["polished_count"] < 3


def test_start_script_auto_restart_and_rebuild_static():
    """静态断言（本机无 PowerShell，未在 Windows 实跑，如实标注）。"""
    raw = (ROOT / "scripts/start.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")          # UTF-8 BOM
    assert b"\r\n" in raw and raw.count(b"\n") == raw.count(b"\r\n")  # CRLF
    start = raw.decode("utf-8-sig")
    assert "Get-NewestWriteTime" in start
    assert "后端源码已更新" in start and "重启后端加载新代码" in start
    # 只停自己启动的：经 Test-PidIdentity 校验后 Stop-ByPidFile
    assert "Test-PidIdentity $BackendPidFile" in start
    assert "不是本脚本启动的" in start and "绝不代杀" in start
    assert "Invoke-FrontendBuildIfStale" in start
    assert "dist 缺失或已过期，自动重新构建" in start
    bat = (ROOT / "scripts/start.bat").read_bytes()
    bat.decode("ascii")                              # .bat 纯 ASCII
    assert bat.count(b"\n") == bat.count(b"\r\n")    # CRLF


def test_progress_percent_not_truncated_to_zero():
    # 83章两轮完成1章曾被整数截断显示0%，Qin误以为卡死
    assert detemplate._progress_percent(1, 2, 1, 83) == 0.5
    assert detemplate._progress_percent(1, 2, 0, 83) == 0
    assert detemplate._progress_percent(2, 2, 83, 83) == 90.0


async def test_detemplate_chapter_timeout_skips_and_progress_visible(api, monkeypatch):
    import asyncio as _asyncio
    db = api["db"]
    pid = await _seed(api)
    seen = {}

    async def slow_agent(db_, **kw):
        task = await db_.col("agent_tasks").find_one(
            {"project_id": pid, "task_type": "detemplate_polish"})
        seen["detail"] = (task.get("checkpoint") or {}).get("progress_detail")
        await _asyncio.sleep(5)
        return {"content": "x", "title": "t"}

    monkeypatch.setattr(detemplate, "detemplate_agent", slow_agent)
    monkeypatch.setattr(detemplate, "CHAPTER_TIMEOUT_SECONDS", 0.2)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    # 每章超时跳过不停批，3章全部记失败并完成
    assert result["failed_count"] == 3 and result["polished_count"] == 0
    # 调用期间当前章进度已落库可见
    assert seen["detail"]["active_chapters"]  # 并发中当前章可见
    assert seen["detail"]["total_in_round"] == 3
    latest = await detemplate.latest_detemplate(db, pid)
    detail = latest["checkpoint"]["progress_detail"]
    assert detail["percent"] == 99.0  # 含失败章自动重试轮
    assert detail["last_chapter_seconds"] >= 0.2
    assert all("超时" in (r.get("error") or "")
               for r in latest["checkpoint"]["results"])


async def test_detemplate_concurrent_and_forbidden_preassigned(api, monkeypatch):
    import asyncio as _asyncio
    db = api["db"]
    pid = await _seed(api)
    await db.set_setting("worker_concurrency", 3)
    state = {"active": 0, "peak": 0, "forbidden": []}

    async def fake_agent(db_, **kw):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        state["forbidden"].append(kw["forbidden_openings"])
        await _asyncio.sleep(0.15)
        state["active"] -= 1
        # 返回与原文等长、套话更少的文本
        return {"content": "账房里算盘声停了。林知遥把欠条拍在桌上，"
                           "谷满囤脸色发白，围观弟子议论纷纷。" * 60,
                "title": "t", "model_attribution": None}

    monkeypatch.setattr(detemplate, "detemplate_agent", fake_agent)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 3, result
    assert state["peak"] >= 2  # 真并发，不是串行
    assert all(isinstance(f, list) for f in state["forbidden"])
    latest = await detemplate.latest_detemplate(db, pid)
    detail = latest["checkpoint"]["progress_detail"]
    assert detail["concurrency"] == 3
    assert detail["remaining_in_round"] == 0


def test_speed_score_prefers_flash_over_pro():
    flash = {"name": "MiMo Flash", "model_name": "mimo-v2.6-flash"}
    pro = {"name": "MiMo Pro", "model_name": "mimo-v2.6-pro"}
    qwen = {"name": "Qwen", "model_name": "qwen3.5-397b"}
    assert detemplate._speed_score(flash) > detemplate._speed_score(pro)
    assert detemplate._speed_score(flash) > detemplate._speed_score(qwen)


async def test_resume_paused_zombie_applies_new_model(api):
    """Qin实证：暂停13/83后开始/续跑都不行、还显示并发润色中。
    RUNNING+paused+旧租约（重启僵尸）续跑须回队列清锁、换模型生效。"""
    from datetime import timedelta
    from app.utils import now as _now
    db = api["db"]
    pid = await _seed(api)
    task = await detemplate.start_detemplate(
        db, pid, "all", 2, 0, model_id=db.primary_id)
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]},
        {"$set": {"status": "RUNNING", "paused": True, "attempts": 3,
                  "locked_by": "dead-worker", "execution_token": "old",
                  "lease_expires_at": _now() - timedelta(seconds=10),
                  "checkpoint.progress_detail": {
                      "done_in_round": 1, "total_in_round": 3,
                      "active_chapters": [{"chapter_number": 2}]}}})
    # latest 状态文案一致：已暂停不显陈旧并发章
    latest = await detemplate.latest_detemplate(db, pid)
    assert latest["checkpoint"]["progress_detail"]["active_chapters"] == []
    # 点「开始」= 按当前设置续跑，换备用模型生效
    resumed = await detemplate.start_detemplate(
        db, pid, "all", 2, 0, model_id=db.backup_id)
    assert resumed["_id"] == task["_id"]
    assert resumed["status"] == "PENDING" and resumed["paused"] is False
    assert resumed["locked_by"] is None and resumed["attempts"] == 0
    assert resumed["payload"]["model_id"] == db.backup_id
    assert resumed["checkpoint"]["progress_detail"]["active_chapters"] == []
    # 专用续跑接口同口径
    client, base = api["client"], api["api"]
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"paused": True}})
    got = data(await client.post(
        base + f"/publishing/projects/{pid}/detemplate/resume",
        json={"scope": "all", "max_rounds": 2, "cost_cap": 0,
              "model_id": db.primary_id}))
    assert got["paused"] is False and got["status"] == "PENDING"
    assert got["payload"]["model_id"] == db.primary_id


async def test_graceful_pause_finishes_inflight(api, monkeypatch):
    """暂停不取消在途章：等待章停、在途章落版本、整批停断点可续。"""
    import asyncio as _asyncio
    db = api["db"]
    pid = await _seed(api)
    await db.set_setting("worker_concurrency", 1)
    calls = {"n": 0}

    async def fake_agent(db_, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            await db_.col("agent_tasks").update_one(
                {"project_id": pid, "task_type": "detemplate_polish"},
                {"$set": {"paused": True}})
        await _asyncio.sleep(0.05)
        return {"content": "账房里算盘声停了。林知遥把欠条拍在桌上，"
                           "谷满囤脸色发白，围观弟子议论纷纷。" * 60,
                "title": "t", "model_attribution": None}

    monkeypatch.setattr(detemplate, "detemplate_agent", fake_agent)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    with pytest.raises(TaskPaused):
        await detemplate.run_detemplate(db, task)
    latest = await detemplate.latest_detemplate(db, pid)
    detail = latest["checkpoint"]["progress_detail"]
    assert detail["done_in_round"] == 1  # 在途章完成落版本
    assert detail["active_chapters"] == []
    # 续跑跑完剩余
    resumed = await detemplate.resume_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, resumed)
    assert result["polished_count"] == 3


def test_frontend_resume_button_not_dead_static():
    vue = (ROOT / "frontend/src/views/Publishing.vue").read_text(
        encoding="utf-8")
    assert "按当前设置续跑" in vue
    assert "/detemplate/resume" in vue
    assert ':disabled="detemplateRunning && !detemplateTask?.paused"' in vue


async def test_failed_chapter_auto_retry_switches_model(api, monkeypatch):
    """失败章不跳过不管：自动重试一轮、换模型、加严提示词。"""
    db = api["db"]
    pid = await _seed(api)
    calls = []

    async def flaky(db_, **kw):
        calls.append((kw["chapter"]["chapter_number"], kw.get("model_id"),
                      kw.get("attempt")))
        if kw["chapter"]["chapter_number"] == 2 and kw.get("attempt", 1) == 1 \
                and len([c for c in calls if c[0] == 2]) <= 2:
            raise ValueError("模拟模型失败")
        text = ("账房里算盘声停了。她把欠条拍在桌上：“三天，少一文都不行。”"
                "老周缩着脖子应声。窗外雨声渐密，她盯着门槛边的湿脚印，"
                "昨晚明明没下雨。这事没完，她把账本锁进柜子，转身去查后院。") * 32
        return {"title": kw["chapter"].get("title") or "", "content": text,
                "model_attribution": None}
    monkeypatch.setattr(detemplate, "detemplate_agent", flaky)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    assert result["failed_count"] == 0, result
    assert result["recovered_count"] == 1, result
    retry_calls = [c for c in calls if c[2] == 2]
    assert retry_calls and retry_calls[0][0] == 2
    first_model = [c[1] for c in calls if c[0] == 2][0]
    assert retry_calls[0][1] != first_model  # 换了模型
    assert result["score_delta_breakdown"]
