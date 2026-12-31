"""十项验收测试（对应需求文档第十节）。全部运行在独立测试库 novel_factory_test 与本地模拟模型服务上。"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from app import config
from app.utils import now
from helpers import (chapter_by_number, create_project, data, planned_project, produce_and_wait, run_worker,
                     set_settings)
from mock_llm import STATE, bad_content, clean_content, short_contradiction_content, _scores


# ==================== 测试1：多项目隔离 ====================
@pytest.mark.anyio
async def test_01_multi_project_isolation(api):
    client, base, db = api["client"], api["api"], api["db"]
    p1 = await planned_project(api, "隔离测试·甲")
    p2 = await planned_project(api, "隔离测试·乙")
    p3 = await planned_project(api, "隔离测试·丙")
    # 每本书添加一个独有人物与独有剧情线
    tags = {"甲": "甲专属人物", "乙": "乙专属人物", "丙": "丙专属人物"}
    for p, tag in zip((p1, p2, p3), ("甲", "乙", "丙")):
        data(await client.post(base + f"/projects/{p['id']}/characters", json={"name": tags[tag], "role": "配角", "identity": f"{tag}书独有"}))
        data(await client.post(base + f"/projects/{p['id']}/arcs", json={"arc_type": "sub", "title": f"{tag}书专属支线", "description": "只属于本书"}))
    # 只让甲书生产第 1 章（产生记忆与人物状态变化）
    await produce_and_wait(api, p1["id"], chapter_number=1)
    ch1 = await chapter_by_number(api, p1["id"], 1)
    assert ch1["status"] == "PUBLISH_PENDING"
    # 1) 人物不串书
    for p, tag in zip((p1, p2, p3), ("甲", "乙", "丙")):
        chars = data(await client.get(base + f"/projects/{p['id']}/characters"))
        names = {c["name"] for c in chars["items"]}
        assert tags[tag] in names
        for other_tag, other_name in tags.items():
            if other_tag != tag:
                assert other_name not in names, "人物串书"
    # 2) 剧情线不串书
    for p, tag in zip((p1, p2, p3), ("甲", "乙", "丙")):
        arcs = data(await client.get(base + f"/projects/{p['id']}/arcs"))["items"]
        titles = {a["title"] for a in arcs}
        assert f"{tag}书专属支线" in titles
        assert all(not (a["title"].endswith("书专属支线") and not a["title"].startswith(tag)) for a in arcs)
    # 3) 章节与记忆不串书
    c2_list = data(await client.get(base + "/chapters", params={"project_id": p2["id"]}))["items"]
    c3_list = data(await client.get(base + "/chapters", params={"project_id": p3["id"]}))["items"]
    assert c2_list == [] and c3_list == []
    m2 = data(await client.get(base + f"/projects/{p2['id']}/memories"))
    m3 = data(await client.get(base + f"/projects/{p3['id']}/memories"))
    assert m2["total"] == 0 and m3["total"] == 0
    m1 = data(await client.get(base + f"/projects/{p1['id']}/memories"))
    assert m1["total"] == 1 and m1["items"][0]["project_id"] == p1["id"]
    # 4) 上下文不串书：乙/丙的上下文不含甲书已发生事实，且人物状态未被甲的剧情污染
    ctx2 = data(await client.get(base + f"/projects/{p2['id']}/context-preview", params={"chapter_number": 2}))
    ctx3 = data(await client.get(base + f"/projects/{p3['id']}/context-preview", params={"chapter_number": 2}))
    ctx1 = data(await client.get(base + f"/projects/{p1['id']}/context-preview", params={"chapter_number": 2}))
    assert ctx2["memories"] == [] and ctx3["memories"] == []
    assert ctx2["facts"] == [] and ctx3["facts"] == []
    assert any("甲专属人物" in c["name"] for c in ctx1["characters"])
    assert not any("甲专属人物" in c["name"] for c in ctx2["characters"] + ctx3["characters"])
    lin1 = next(c for c in ctx1["characters"] if c["name"] == "林砚")
    lin2 = next(c for c in ctx2["characters"] if c["name"] == "林砚")
    assert lin1["condition"] == "重伤" and lin2["condition"] == "正常", "人物状态串书"
    # 5) 数据库层所有小说业务数据都带正确 project_id
    for coll in ("characters", "plot_arcs", "story_memories", "chapters", "reviews", "compliance_checks", "originality_checks"):
        async for doc in db.col(coll).find({}):
            assert doc.get("project_id") in {p1["id"], p2["id"], p3["id"]}
            if coll == "story_memories":
                assert doc["project_id"] == p1["id"]
            if coll == "chapters":
                assert doc["project_id"] == p1["id"]


# ==================== 测试2：模型切换 ====================
@pytest.mark.anyio
async def test_02_model_failover(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "换模型测试", genre="悬疑脑洞", description="测试主备切换")
    STATE.fail_models = {"mock-primary": 500}
    data(await client.post(base + f"/projects/{p['id']}/auto-plan"))
    await run_worker(api)
    task = data(await client.get(base + "/tasks", params={"project_id": p["id"]}))["items"][0]
    assert task["status"] == "APPROVED", task.get("error")
    # 主模型失败记录 + 备用模型接管成功记录
    usage = data(await client.get(base + "/costs/usage", params={"project_id": p["id"], "page_size": 100}))["items"]
    failed = [u for u in usage if not u["success"]]
    success = [u for u in usage if u["success"]]
    assert len(failed) >= 1 and all(u["model_config_id"] == db.primary_id for u in failed)
    assert len(success) >= 1 and all(u["model_config_id"] == db.backup_id for u in success)
    assert all(u["fallback_from"] == db.primary_id for u in success)
    assert all(u["cost"] > 0 for u in success)
    assert any("切换备用模型" in l["message"] or l["category"] == "model_fallback" for l in
               data(await client.get(base + "/logs", params={"page_size": 100}))["items"])
    # 任务检查点已推进完成；小说已生成策划
    proj = data(await client.get(base + f"/projects/{p['id']}"))
    assert proj["total_outline"] and proj["status"] == "writing"
    bible = data(await client.get(base + f"/projects/{p['id']}/bible"))
    assert len(bible["rules"]) >= 1


# ==================== 测试3：章节生产（从空白项目开始） ====================
@pytest.mark.anyio
async def test_03_chapter_production_from_blank(api):
    client, base, db = api["client"], api["api"], api["db"]
    # 1) 空白项目
    p = await create_project(api, "待选题项目", genre="", description="")
    # 2) 选题：每轮 10 个候选，前 3 名进入策划
    gen = data(await client.post(base + "/topics/generate", json={"project_id": p["id"], "round": 1}))
    assert len(gen["candidates"]) == 10
    assert len(gen["shortlisted"]) == 3
    assert all(c["status"] == "shortlisted" for c in gen["shortlisted"])
    assert {c["ranking"] for c in gen["shortlisted"]} == {1, 2, 3}
    total_scores = [c["total_score"] for c in gen["candidates"]]
    assert total_scores == sorted(total_scores, reverse=True)
    # 未进入前 3 的方向不可采用
    rejected = next(c for c in data(await client.get(base + "/topics", params={"batch_id": gen["batch_id"], "page_size": 20}))["items"] if c["status"] == "rejected")
    r = await client.post(base + f"/topics/{rejected['id']}/adopt", json={})
    assert r.status_code == 400
    # 3) 采用第 1 名 → 项目更新
    adopted = data(await client.post(base + f"/topics/{gen['shortlisted'][0]['id']}/adopt", json={"project_id": p["id"]}))
    assert adopted["name"] == gen["shortlisted"][0]["title"]
    assert adopted["topic"]["hook"]
    # 4) 自动策划：总编 → 世界观 → 人物 → 剧情线 → 前 6 章计划
    data(await client.post(base + f"/projects/{p['id']}/auto-plan"))
    await run_worker(api)
    bible = data(await client.get(base + f"/projects/{p['id']}/bible"))
    assert bible["world_background"] and len(bible["rules"]) == 2 and len(bible["locations"]) == 2
    chars = data(await client.get(base + f"/projects/{p['id']}/characters"))
    assert chars["total"] == 4 and {c["name"] for c in chars["items"]} >= {"林砚", "苏晚", "老沈" if False else "老周", "陆沉"}
    arcs = data(await client.get(base + f"/projects/{p['id']}/arcs"))["items"]
    assert any(a["arc_type"] == "main" for a in arcs) and any(a["arc_type"] == "sub" for a in arcs)
    plans = data(await client.get(base + f"/projects/{p['id']}/chapter-plans", params={"page_size": 50}))
    assert plans["total"] == 6
    # 5) 连续生产第 1、2 章
    res = await produce_and_wait(api, p["id"], count=2)
    assert res["chapter_numbers"] == [1, 2]
    for n in (1, 2):
        ch = await chapter_by_number(api, p["id"], n)
        assert ch is not None and ch["status"] == "PUBLISH_PENDING"
        assert ch["word_count"] >= 2000 and ch["summary"] and ch["characters"] and ch["events"]
        assert ch["character_changes"] and ch["timeline_changes"] and ch["foreshadow_changes"]
        assert ch["version_count"] == 1 and len(ch["versions"]) == 1 and ch["versions"][0]["source"] == "final"
        assert len(ch["reviews"]) == 1 and ch["reviews"][0]["passed"] is True and ch["reviews"][0]["total"] >= 85
        assert len(ch["reviews"][0]["scores"]) == 6
        assert len(ch["originality_checks"]) == 1 and ch["originality_checks"][0]["passed"] is True
        assert len(ch["compliance_checks"]) == 1 and ch["compliance_checks"][0]["passed"] is True
        assert ch["model_records"]
        # 接口只下发相对路径（不泄本机目录），按文件名在归档目录定位
        assert not Path(ch["archive_path"]).is_absolute()
        archive = next(config.ARCHIVE_DIR.rglob(Path(ch["archive_path"]).name))
        assert archive.exists() and ch["content"][:50] in archive.read_text(encoding="utf-8")
    # 6) 任务状态机流转记录
    tasks = data(await client.get(base + "/tasks", params={"project_id": p["id"], "task_type": "write_chapter"}))["items"]
    t1 = next(t for t in tasks if t["payload"]["chapter_number"] == 1)
    detail = data(await client.get(base + f"/tasks/{t1['id']}"))
    flow = [lg["to_status"] for lg in detail["logs"]]
    assert flow == ["PENDING", "RUNNING", "REVIEWING", "APPROVED", "ARCHIVED", "PUBLISH_PENDING"], flow
    assert detail["status"] == "PUBLISH_PENDING"
    # 7) 幂等：重复提交第 1 章不会产生重复章节或重复任务
    again = data(await client.post(base + f"/projects/{p['id']}/produce", json={"chapter_number": 1}))
    assert again["deduplicated"] == 1
    await run_worker(api)
    assert await db.col("chapters").count_documents({"project_id": p["id"], "chapter_number": 1}) == 1
    assert await db.col("chapters").count_documents({"project_id": p["id"]}) == 2
    # 8) 记忆、伏笔、发布准备队列
    mems = data(await client.get(base + f"/projects/{p['id']}/memories"))
    assert mems["total"] == 2
    fs = data(await client.get(base + f"/projects/{p['id']}/foreshadows"))["items"]
    assert any(f["title"] == "青铜钥匙的来历" for f in fs)
    recs = data(await client.get(base + "/publishing/records", params={"project_id": p["id"], "page_size": 20}))
    assert recs["total"] == 2 and all(r["status"] == "PUBLISH_PENDING" for r in recs["items"])
    # 9) 已归档正文不会被覆盖：再次强行执行同一任务不改变内容与版本
    before = await db.col("chapters").find_one({"_id": ch["id"]})
    await db.col("agent_tasks").update_one({"_id": t1["id"]}, {"$set": {"status": "PENDING", "paused": False, "checkpoint": {}}})
    await run_worker(api)
    after = await db.col("chapters").find_one({"_id": ch["id"]})
    assert after["content"] == before["content"] and after["version_count"] == before["version_count"]
    assert await db.col("chapters").count_documents({"project_id": p["id"]}) == 2


# ==================== 测试4：记忆一致性 ====================
@pytest.mark.anyio
async def test_04_memory_consistency(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "记忆一致性测试")
    await produce_and_wait(api, p["id"], chapter_number=1)
    char = await db.col("characters").find_one({"project_id": p["id"], "name": "林砚"})
    assert char["current_state"]["condition"] == "重伤"
    assert char["current_state"]["location"] == "青石镇旧井"
    assert char["last_updated_chapter"] == 1 and char["version"] == 2
    mem1 = await db.col("story_memories").find_one({"project_id": p["id"], "chapter_number": 1})
    assert mem1["version"] == 1 and mem1["source_chapter"] == 1 and mem1["source_version"] == 1
    assert "第1天：青铜钥匙与三十年前商队有关。" in mem1["facts"]
    # 第 2 章生成时必须读到最新人物状态（重伤）
    STATE.prompts.clear()
    await produce_and_wait(api, p["id"], chapter_number=2)
    draft_prompts = [x for x in STATE.prompts if x["marker"] == "chapter_draft"]
    assert len(draft_prompts) == 1
    prompt = draft_prompts[0]["user"]
    assert "金砚" not in prompt  # 防串名占位
    assert "林砚（主角）：位置=青石镇旧井；状态=重伤" in prompt, "第2章主笔上下文未读取到人物最新状态"
    assert "第1天：青铜钥匙与三十年前商队有关。" in prompt
    assert "青铜钥匙的来历" in prompt
    # 第 2 章结束后新增 knowledge 变化并递增人物版本
    char2 = await db.col("characters").find_one({"project_id": p["id"], "name": "林砚"})
    assert "青铜钥匙能打开旧井暗渠" in char2["current_state"]["knowledge"]
    assert char2["last_updated_chapter"] == 2 and char2["version"] == 3
    mem2 = await db.col("story_memories").find_one({"project_id": p["id"], "chapter_number": 2})
    assert mem2["version"] == 1 and mem2["character_changes"][0]["character"] == "林砚"
    # 第 3 章上下文预览包含累计记忆与最新知识
    ctx3 = data(await client.get(base + f"/projects/{p['id']}/context-preview", params={"chapter_number": 3}))
    lin = next(c for c in ctx3["characters"] if c["name"] == "林砚")
    assert "青铜钥匙能打开旧井暗渠" in lin["knowledge"]
    assert len(ctx3["memories"]) == 2 and len(ctx3["facts"]) >= 4
    # 伏笔状态被推进
    fs = await db.col("foreshadows").find_one({"project_id": p["id"], "title": "青铜钥匙的来历"})
    assert fs["status"] in ("in_progress", "open") and len(fs["history"]) == 2


# ==================== 测试5：剧情矛盾 ====================
@pytest.mark.anyio
async def test_05_plot_contradiction_detection(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "矛盾检测测试")
    await produce_and_wait(api, p["id"], chapter_number=1)
    # 人为制造：林砚已死亡 + 时间线跳回第9天 + 他仍在笑道行动
    await db.col("characters").update_one({"project_id": p["id"], "name": "林砚"},
                                          {"$set": {"current_state.condition": "死亡", "current_state.summary": "第1章已死亡"}})
    await set_settings(api, {"max_rework_rounds": 0})
    STATE.draft_queue = [short_contradiction_content(2)]
    await produce_and_wait(api, p["id"], chapter_number=2)
    ch = await chapter_by_number(api, p["id"], 2)
    # Qin 定版全程自动：返工上限(0)耗尽自动选优归档待发布，不停人工
    assert ch["status"] == "PUBLISH_PENDING"
    assert ch["auto_selected"]["reason"] == "返工上限自动选优通过"
    assert ch["publish_risk_flags"]
    assert len(ch["reviews"]) == 1
    rv = ch["reviews"][0]
    assert rv["passed"] is False and rv["total"] < 85
    issues = rv["issues"]
    types = {i["type"] for i in issues}
    assert "人物一致性" in types, "未发现死亡人物继续行动的设定冲突"
    assert "时间线矛盾" in types, "未发现时间线冲突"
    assert "剧情逻辑" in types, "未发现模型审查的剧情逻辑问题"
    # 每条问题必须有原文证据、位置、建议与严重程度
    for it in issues:
        assert it["evidence"] and it["location"] and it["suggestion"] and it["severity"] in ("critical", "major", "minor")
    crit = [i for i in issues if i["severity"] == "critical" and i["type"] == "人物一致性"]
    assert crit and "林砚" in crit[0]["evidence"]
    tl = [i for i in issues if i["type"] == "时间线矛盾"]
    assert any("第9天" in i["evidence"] for i in tl)
    task = data(await client.get(base + "/tasks", params={"project_id": p["id"], "task_type": "write_chapter"}))["items"]
    t2 = next(t for t in task if t["payload"]["chapter_number"] == 2)
    assert t2["status"] == "PUBLISH_PENDING"
    # 审核记录可通过审核列表接口查询
    rlist = data(await client.get(base + "/reviews", params={"project_id": p["id"], "passed": "false"}))
    assert rlist["total"] >= 1 and any(x["id"] == rv["id"] for x in rlist["items"])


# ==================== 测试6：自动返工 ====================
@pytest.mark.anyio
async def test_06_auto_rework(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "自动返工测试")
    # 第 1 轮：质量分低 + 重复段落 + 剧情漏洞；第 2 轮：正常高分
    STATE.draft_queue = [bad_content(1)]
    STATE.quality_queue = [{
        "scores": _scores(70),
        "issues": [{"type": "剧情逻辑", "severity": "major", "evidence": "已经被关进地牢的陆沉忽然出现在旧井旁",
                    "location": "倒数第二段", "suggestion": "删除陆沉无解释的出场，或补充越狱铺垫"},
                   {"type": "重复表达", "severity": "major", "evidence": "苏晚把短刃重新系紧，回头看了一眼老周，两人谁也没有再说话",
                    "location": "中后段", "suggestion": "删除重复段落"}],
        "summary": "存在重复段落与明显剧情漏洞"}
    ]
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["status"] == "PUBLISH_PENDING"
    assert ch["version_count"] == 2, "应产生草稿与返工两个版本"
    assert len(ch["versions"]) == 2
    assert ch["versions"][0]["source"] == "draft" and ch["versions"][1]["source"] == "final"
    assert len(ch["reviews"]) == 2
    first, second = ch["reviews"]
    assert first["passed"] is False and any(i["type"] == "重复表达" for i in first["issues"])
    assert any(i["type"] == "剧情逻辑" and i["severity"] == "major" for i in first["issues"])
    assert second["passed"] is True and second["total"] >= 85
    # 返工后的正文不含重复段落与漏洞句
    assert ch["content"].count("苏晚把短刃重新系紧，回头看了一眼老周") == 0
    assert "已经被关进地牢的陆沉忽然出现" not in ch["content"]
    assert ch["stats"]["rework_count"] == 1
    # 任务状态记录包含 REVISING 与多次 REVIEWING
    tasks = data(await client.get(base + "/tasks", params={"project_id": p["id"], "task_type": "write_chapter"}))["items"]
    t = data(await client.get(base + f"/tasks/{tasks[0]['id']}"))
    flow = [lg["to_status"] for lg in t["logs"]]
    assert flow.count("REVIEWING") == 2 and flow.count("REVISING") == 1
    assert flow[-1] == "PUBLISH_PENDING" and t["rework_count"] == 1
    # 版本对比接口
    cmp_ = data(await client.get(base + f"/chapters/{ch['id']}/versions/compare", params={"from_version": 1, "to_version": 2}))
    assert cmp_["from"]["version_number"] == 1 and cmp_["to"]["version_number"] == 2
    assert cmp_["stats"]["removed"] >= 2
    assert "已经被关进地牢的陆沉" in cmp_["from"]["content"] and "已经被关进地牢的陆沉" not in cmp_["to"]["content"]

    # 6b) 返工上限：仍不合格自动选优归档待发布（Qin 定版，不停人工）
    p2 = await planned_project(api, "返工上限测试")
    await set_settings(api, {"max_rework_rounds": 2})
    STATE.draft_queue = [bad_content(1), bad_content(1), bad_content(1)]
    STATE.quality_queue = [
        {"scores": _scores(60), "issues": [{"type": "剧情逻辑", "severity": "major", "evidence": "陆沉忽然出现在旧井旁",
                                            "location": "倒数第二段", "suggestion": "修复漏洞"}], "summary": "仍有漏洞"},
        {"scores": _scores(60), "issues": [{"type": "剧情逻辑", "severity": "major", "evidence": "陆沉忽然出现在旧井旁",
                                            "location": "倒数第二段", "suggestion": "修复漏洞"}], "summary": "仍有漏洞"},
        {"scores": _scores(60), "issues": [{"type": "剧情逻辑", "severity": "major", "evidence": "陆沉忽然出现在旧井旁",
                                            "location": "倒数第二段", "suggestion": "修复漏洞"}], "summary": "仍有漏洞"},
    ]
    await produce_and_wait(api, p2["id"], chapter_number=1)
    ch_fail = await chapter_by_number(api, p2["id"], 1)
    assert ch_fail["status"] == "PUBLISH_PENDING"
    assert ch_fail["version_count"] == 3 and len(ch_fail["reviews"]) == 3
    assert all(r["passed"] is False for r in ch_fail["reviews"])
    assert ch_fail["auto_selected"]["total"] == 60
    assert any(r.get("auto_selected_pass") for r in ch_fail["reviews"])
    tasks2 = data(await client.get(base + "/tasks", params={"project_id": p2["id"], "task_type": "write_chapter"}))["items"]
    assert tasks2[0]["status"] == "PUBLISH_PENDING"


# ==================== 测试7：断点恢复 ====================
@pytest.mark.anyio
async def test_07_checkpoint_resume(api):
    client, base, db, worker = api["client"], api["api"], api["db"], api["worker"]
    p = await planned_project(api, "断点恢复测试")
    STATE.prompts.clear()
    # 提交第 1 章生产任务
    res = data(await client.post(base + f"/projects/{p['id']}/produce", json={"chapter_number": 1}))
    task_id = res["tasks"][0]["id"]
    # 模拟“服务在场景计划完成后、主笔生成正文前崩溃”：任务处于 RUNNING，租约已过期，检查点停在 draft
    scene_plan = {"scenes": [{"index": 1, "title": "地图与纸条", "location": "旧书铺", "characters": ["苏晚", "老周"]}]}
    await db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {
        "status": "RUNNING", "attempts": 1, "locked_by": "crashed-worker",
        "lease_expires_at": now() - timedelta(seconds=30), "started_at": now(),
        "checkpoint": {"stage": "draft", "scene_plan": scene_plan["scenes"]}, "progress": 35}})
    await db.col("task_logs").insert_one({"_id": "tlog_manual_1", "task_id": task_id, "project_id": p["id"],
                                          "from_status": "PENDING", "to_status": "RUNNING", "reason": "崩溃前领取",
                                          "created_at": now()})
    # “重启服务”后的新 worker 回收过期租约并继续
    restarted = type(worker)(db, worker_id="restarted-worker")
    recovered = await restarted.recover_stale()
    assert recovered == 1
    t_after_recover = await db.col("agent_tasks").find_one({"_id": task_id})
    assert t_after_recover["status"] == "PENDING" and t_after_recover["resume_count"] == 1
    assert t_after_recover["checkpoint"]["stage"] == "draft", "断点检查点必须保留"
    processed = await restarted.run_until_idle()
    assert processed == 1
    final = await db.col("agent_tasks").find_one({"_id": task_id})
    assert final["status"] == "PUBLISH_PENDING" and final["attempts"] == 2
    # 断点恢复后不重复执行已完成的场景计划阶段
    assert STATE.counts.get("scene_plan", 0) == 0, "恢复后不应重新调用场景计划"
    assert STATE.counts.get("chapter_draft", 0) == 1
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["status"] == "PUBLISH_PENDING" and ch["version_count"] == 1
    logs = data(await client.get(base + f"/tasks/{task_id}/logs"))["items"]
    assert any("断点恢复" in lg["reason"] for lg in logs)
    assert [lg["to_status"] for lg in logs][-1] == "PUBLISH_PENDING"
    # 超过最大尝试次数的过期任务直接失败，不无限恢复
    task2, _ = __import__("app.production", fromlist=["enqueue_task"]).enqueue_task.__wrapped__(db, p["id"], "write_chapter", {}) if False else (None, None)
    from app.production import enqueue_task
    t2, _ = await enqueue_task(db, p["id"], "write_chapter", {"chapter_number": 99})
    await db.col("agent_tasks").update_one({"_id": t2["_id"]}, {"$set": {
        "status": "RUNNING", "attempts": 3, "max_attempts": 3, "locked_by": "dead", "lease_expires_at": now() - timedelta(seconds=5)}})
    assert await restarted.recover_stale() == 0
    t2_after = await db.col("agent_tasks").find_one({"_id": t2["_id"]})
    assert t2_after["status"] == "FAILED" and "最大尝试次数" in t2_after["error"]


# ==================== 测试8：成本统计 ====================
@pytest.mark.anyio
async def test_08_cost_accounting(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "成本统计测试", )
    await produce_and_wait(api, p["id"], chapter_number=1)
    usage = [u async for u in db.col("model_usage").find({"project_id": p["id"]})]
    assert len(usage) >= 8
    rates = {db.primary_id: (0.001, 0.002), db.backup_id: (0.002, 0.004)}
    expected_cost = 0.0
    for u in usage:
        assert u["success"] is True
        rin, rout = rates[u["model_config_id"]]
        exp = u["prompt_tokens"] / 1000 * rin + u["completion_tokens"] / 1000 * rout
        assert abs(u["cost"] - exp) < 1e-6, "单次调用费用计算不正确"
        assert u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]
        expected_cost += exp
    summary = data(await client.get(base + "/costs/summary", params={"project_id": p["id"], "days": 1}))
    totals = summary["totals"]
    assert totals["calls"] == len(usage) == totals["success_calls"] and totals["failed_calls"] == 0
    assert totals["prompt_tokens"] == sum(u["prompt_tokens"] for u in usage)
    assert totals["completion_tokens"] == sum(u["completion_tokens"] for u in usage)
    assert totals["total_tokens"] == sum(u["total_tokens"] for u in usage)
    assert abs(totals["cost"] - expected_cost) < 1e-5
    assert abs(sum(m["calls"] for m in summary["by_model"]) - totals["calls"]) < 1e-9
    assert abs(sum(m["cost"] for m in summary["by_model"]) - totals["cost"]) < 1e-5
    assert abs(sum(m["cost"] for m in summary["by_agent"]) - totals["cost"]) < 1e-5
    assert abs(sum(m["cost"] for m in summary["by_project"]) - totals["cost"]) < 1e-5
    assert sum(d["calls"] for d in summary["by_day"]) == totals["calls"]
    # 调用列表分页与总数
    lst = data(await client.get(base + "/costs/usage", params={"project_id": p["id"], "page_size": 100}))
    assert lst["total"] == len(usage) and abs(sum(u["cost"] for u in lst["items"]) - totals["cost"]) < 1e-5
    # 任务成本与项目概览成本一致
    tasks = data(await client.get(base + "/tasks", params={"project_id": p["id"]}))["items"]
    assert abs(sum(t["cost"] for t in tasks) - totals["cost"]) < 1e-5
    ov = data(await client.get(base + f"/projects/{p['id']}/overview"))
    assert abs(ov["cost"]["cost"] - totals["cost"]) < 1e-5 and ov["cost"]["calls"] == totals["calls"]
    # 预算上限：超限后拒绝调用，任务失败并说明原因
    p2 = await create_project(api, "预算上限测试", genre="悬疑", description="预算测试", cost_limit=0.000001)
    data(await client.post(base + f"/projects/{p2['id']}/auto-plan"))
    before = await db.col("model_usage").count_documents({})
    await run_worker(api)
    t = data(await client.get(base + "/tasks", params={"project_id": p2["id"]}))["items"][0]
    assert t["status"] == "FAILED" and "费用上限" in (t.get("error") or "")
    # 口径变化：调用前按提示长度 + max_tokens 预估费用，预估已超限时第一次调用
    # 就被拒绝（旧口径允许第一次调用越线后才拦），不产生任何模型调用记录与花费。
    after = await db.col("model_usage").count_documents({})
    assert after - before == 0, f"预算预估超限后仍产生了模型调用：{after - before}"
    proj_cost = sum([u["cost"] async for u in db.col("model_usage").find({"project_id": p2["id"], "success": True})])
    assert proj_cost == 0


# ==================== 测试9：发布保护 ====================
@pytest.mark.anyio
async def test_09_publish_protection(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "发布保护测试")
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    recs = data(await client.get(base + "/publishing/records", params={"project_id": p["id"]}))["items"]
    assert len(recs) == 1 and recs[0]["status"] == "PUBLISH_PENDING" and recs[0]["published_at"] is None
    assert recs[0]["mode"] == "manual_export" and "未获得" in recs[0]["note"]
    # 生产完成后系统未执行任何自动发布，章节停留在待发布
    assert ch["status"] == "PUBLISH_PENDING" and ch["publish_status"] == "PUBLISH_PENDING"
    # 自动发布请求必须被拒绝（409），并记录拒绝日志
    r = await client.post(base + f"/publishing/records/{recs[0]['id']}/attempt-auto")
    assert r.status_code == 409 and "未获得" in r.json()["detail"]
    assert (await db.col("publishing_records").find_one({"_id": recs[0]["id"]}))["status"] == "PUBLISH_PENDING"
    logs = data(await client.get(base + "/logs", params={"category": "publishing_denied"}))["items"]
    assert len(logs) >= 1
    # 系统配置也无法开启自动发布
    r = await client.put(base + "/settings", json={"values": {"auto_publish_enabled": True}})
    assert r.status_code == 400
    r = await client.put(base + "/settings", json={"values": {"publish_mode": "auto_browser"}})
    assert r.status_code == 400
    health = data(await client.get(base + "/health"))
    assert health["auto_publish_available"] is False and health["publish_mode"] == "manual_export"
    # 生成发布包：内容齐全、检查通过、状态仍为待发布
    job = data(await client.post(base + "/publishing/prepare", json={"project_id": p["id"]}))
    assert job["status"] == "PUBLISH_PENDING" and job["checks"]["all_passed"] is True
    pkg = data(await client.get(base + f"/publishing/jobs/{job['id']}/package"))
    paths = {f["path"] for f in pkg["files"]}
    assert {"publish_info.md", "meta.json", "manifest.json"} <= paths
    assert any(p.startswith("chapters/chapter_0001") for p in paths)
    assert pkg["meta"]["title"] and pkg["meta"]["description"] and pkg["meta"]["tags"]
    assert job["id"] in str(job["package_path"])
    # 下载 zip
    zres = await client.get(base + f"/publishing/jobs/{job['id']}/download")
    assert zres.status_code == 200 and zres.headers["content-type"].startswith("application/zip") and len(zres.content) > 500
    # 人工发布后回填结果；重复发布被拒绝（防重复发布）
    recs2 = data(await client.get(base + "/publishing/records", params={"project_id": p["id"], "page_size": 20}))["items"]
    rec_ready = next(x for x in recs2 if x["job_id"] == job["id"])
    mp = data(await client.post(base + f"/publishing/records/{rec_ready['id']}/mark-published",
                                json={"result": "已在作者后台人工发布", "url": "https://fanqienovel.com/"}))
    assert mp["status"] == "PUBLISHED" and mp["published_at"]
    again = await client.post(base + f"/publishing/records/{rec_ready['id']}/mark-published", json={})
    assert again.status_code == 400
    ch_after = data(await client.get(base + f"/chapters/{ch['id']}"))
    assert ch_after["status"] == "PUBLISHED" and ch_after["publish_status"] == "PUBLISHED"
    # 新生成的任务不会为已发布章节重复创建发布记录
    assert await db.col("chapters").count_documents({"project_id": p["id"], "chapter_number": 1}) == 1


# ==================== 测试10：完整导出 ====================
@pytest.mark.anyio
async def test_10_full_project_export(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "完整导出测试")
    await produce_and_wait(api, p["id"], count=2)
    exp = data(await client.get(base + f"/projects/{p['id']}/export"))
    out = Path(exp["dir"])
    zip_path = Path(exp["zip_path"])
    assert out.exists() and zip_path.exists()
    manifest = exp["manifest"]
    expected_counts = {"chapters": 2, "characters": 4, "chapter_plans": 6, "story_memories": 2, "reviews": 2,
                       "originality_checks": 2, "compliance_checks": 2, "foreshadows": 1}
    for k, v in expected_counts.items():
        assert manifest["counts"][k] >= v, f"{k} 导出数量不足: {manifest['counts']}"
    must_files = ["project.json", "outline.md", "story_bible/world.md", "story_bible/characters.md",
                  "story_bible/story_bible.json", "story_bible/characters.json", "story_bible/character_relations.json",
                  "story_bible/plot_arcs.json", "story_bible/chapter_plans.json", "story_bible/foreshadows.json",
                  "story_bible/story_memories.json", "chapters/chapter_0001.md", "chapters/chapter_0002.md",
                  "chapters.json", "chapter_versions.json", "reviews.json", "originality_checks.json",
                  "compliance_checks.json", "publishing.json", "manifest.json"]
    for f in must_files:
        assert (out / f).exists(), f"缺少导出文件 {f}"
        assert f in manifest["files"]
    # 内容完整性校验：章节正文与数据库一致，人物/世界观/大纲非空
    import zipfile
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert set(must_files) <= names
        ch_docs = json.loads(zf.read("chapters.json").decode("utf-8"))
        assert len(ch_docs) == 2
        for doc in ch_docs:
            md = zf.read(f"chapters/chapter_{doc['chapter_number']:04d}.md").decode("utf-8")
            assert doc["content"] in md and doc["title"] in md
    charset = json.loads((out / "story_bible/characters.json").read_text(encoding="utf-8"))
    assert len(charset) == 4 and all(c["name"] and c["personality"] and c["current_state"] for c in charset)
    bible = json.loads((out / "story_bible/story_bible.json").read_text(encoding="utf-8"))
    assert bible["world_background"] and len(bible["rules"]) == 2
    outline = (out / "outline.md").read_text(encoding="utf-8")
    assert "总体大纲" in outline and "青铜钥匙" in outline
    chars_md = (out / "story_bible/characters.md").read_text(encoding="utf-8")
    assert "林砚" in chars_md and "重伤" in chars_md
    world_md = (out / "story_bible/world.md").read_text(encoding="utf-8")
    assert "青石镇" in world_md and "旧井规则" in world_md
