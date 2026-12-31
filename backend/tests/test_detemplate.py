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


def test_assign_variants_adjacent_different():
    chapters = _chapters(83)
    for round_no in (1, 2):
        assigns = detemplate.assign_variants(chapters, round_no)
        names = [a["variant"]["name"] for a in assigns]
        assert all(a != b for a, b in zip(names, names[1:]))
        assert len(set(names)) >= 6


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
    assert detail["percent"] == 90.0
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
