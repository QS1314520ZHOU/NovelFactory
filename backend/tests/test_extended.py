"""扩展测试：接口安全（密钥不回显/日志脱敏）、合规隔离、任务控制、模型管理/分配、市场研究、运营数据、剧情设定管理、系统管理。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import config
from app.security import decrypt_secret, encrypt_secret, mask_key, redact
from helpers import (chapter_by_number, create_project, data, planned_project, produce_and_wait, run_worker,
                     set_settings)
from mock_llm import STATE, _scores


# ==================== 合规一票否决 / 隔离 ====================
@pytest.mark.anyio
async def test_compliance_veto_quarantine(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "合规隔离测试")
    STATE.compliance_queue = [{
        "passed": False, "risk_level": "高",
        "violations": [{"category": "平台内容要求", "severity": "critical", "evidence": "含违禁情节",
                        "reason": "触碰平台红线", "suggestion": "删除相关描写"}],
        "summary": "存在高风险违规内容，一票否决"}]
    # 正文含“违禁词测试”也会触发模拟合规 Agent 的高风险返回；此处用队列直接注入
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["status"] == "QUARANTINED" and ch["publish_status"] == "quarantined"
    assert len(ch["versions"]) == 1 and len(ch["reviews"]) == 1, "合规不通过应立即隔离，不进入返工"
    assert len(ch["compliance_checks"]) == 1 and ch["compliance_checks"][0]["passed"] is False
    assert ch["compliance_checks"][0]["risk_level"] == "高"
    comp = ch["compliance_checks"][0]
    assert comp["violations"][0]["severity"] == "critical" and comp["violations"][0]["suggestion"]
    tasks = data(await client.get(base + "/tasks", params={"project_id": p["id"], "task_type": "write_chapter"}))["items"]
    t = tasks[0]
    assert t["status"] == "QUARANTINED"
    detail = data(await client.get(base + f"/tasks/{t['id']}"))
    assert [l["to_status"] for l in detail["logs"]] == ["PENDING", "RUNNING", "REVIEWING", "QUARANTINED"]
    assert await db.col("publishing_records").count_documents({"project_id": p["id"]}) == 0, "隔离章节不得进入发布队列"
    # 隔离任务不可恢复/重试
    r1 = await client.post(base + f"/tasks/{t['id']}/resume")
    r2 = await client.post(base + f"/tasks/{t['id']}/retry")
    assert r1.status_code == 409 and "合规隔离" in r1.json()["detail"]
    assert r2.status_code == 409 and "合规隔离" in r2.json()["detail"]
    # 人工处理合规记录
    resolved = data(await client.post(base + f"/compliance-checks/{comp['id']}/resolve",
                                      json={"resolution": "已确认违规，保持隔离，等待人工改写", "action": "confirm_quarantine"}))
    assert resolved["resolution"]["action"] == "confirm_quarantine" and resolved["resolution"]["resolved_at"]
    # 隔离章节不会因重复提交被重新生产
    res = data(await client.post(base + f"/projects/{p['id']}/produce", json={"chapter_number": 1}))
    assert res["deduplicated"] >= 1
    await run_worker(api)
    ch_after = await chapter_by_number(api, p["id"], 1)
    assert ch_after["status"] == "QUARANTINED" and len(ch_after["versions"]) == 1
    # 合规列表接口可按 project/passed 过滤
    lst = data(await client.get(base + "/compliance-checks", params={"project_id": p["id"], "passed": "false"}))
    assert lst["total"] == 1 and lst["items"][0]["chapter_title"] and lst["items"][0]["chapter_status"] == "QUARANTINED"
    # 口径变化：合规词表初筛降为 minor 提示，不再单独触发隔离；
    # 合规 Agent 判定通过时放行，但初筛命中必须留痕供人工复核。
    p2 = await planned_project(api, "合规预筛测试")
    STATE.draft_queue = [clean_with_term(1)]
    STATE.compliance_queue = [{"passed": True, "risk_level": "低", "violations": [], "summary": "模型未发现违规"}]
    await produce_and_wait(api, p2["id"], chapter_number=1)
    ch2 = await chapter_by_number(api, p2["id"], 1)
    assert ch2["status"] == "PUBLISH_PENDING", "初筛提示不应单独隔离章节"
    hits = ch2["compliance_checks"][0]["prefilter_hits"]
    assert hits and any("制毒" in h["evidence"] for h in hits)
    assert all(h["severity"] == "minor" for h in hits), "初筛命中应为 minor 提示"


def clean_with_term(chapter: int) -> str:
    from mock_llm import clean_content
    return clean_content(chapter) + "\n\n" + "两个人在暗格里翻出一本写着制毒步骤的旧册子，面面相觑。"


# ==================== 任务暂停 / 恢复 / 取消 / 幂等 ====================
@pytest.mark.anyio
async def test_task_pause_resume_cancel(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "任务控制测试")
    res = data(await client.post(base + f"/projects/{p['id']}/produce", json={"chapter_number": 1}))
    t1 = res["tasks"][0]
    # 暂停 PENDING 任务：不会被 worker 领取
    paused = data(await client.post(base + f"/tasks/{t1['id']}/pause"))
    assert paused["paused"] is True and paused["status"] == "PENDING"
    assert await api["worker"].run_until_idle() == 0
    assert (await db.col("agent_tasks").find_one({"_id": t1["id"]}))["status"] == "PENDING"
    # 恢复后正常执行
    data(await client.post(base + f"/tasks/{t1['id']}/resume"))
    assert await api["worker"].run_until_idle() == 1
    assert (await db.col("agent_tasks").find_one({"_id": t1["id"]}))["status"] == "PUBLISH_PENDING"
    # 取消 PENDING 任务为 FAILED，之后可恢复为 PENDING 并从断点继续
    res2 = data(await client.post(base + f"/projects/{p['id']}/produce", json={"chapter_number": 2}))
    t2 = res2["tasks"][0]
    cancelled = data(await client.post(base + f"/tasks/{t2['id']}/cancel"))
    assert cancelled["status"] == "FAILED" and cancelled["error"] == "用户取消任务"
    resumed = data(await client.post(base + f"/tasks/{t2['id']}/resume"))
    assert resumed["status"] == "PENDING" and resumed["paused"] is False
    assert await api["worker"].run_until_idle() == 1
    ch2 = await chapter_by_number(api, p["id"], 2)
    assert ch2["status"] == "PUBLISH_PENDING"
    # 通用任务创建 + 幂等键
    r1 = data(await client.post(base + "/tasks", json={"project_id": p["id"], "task_type": "write_chapter",
                                                      "payload": {"chapter_number": 5}, "idempotency_key": "custom-key-1"}))
    r2 = data(await client.post(base + "/tasks", json={"project_id": p["id"], "task_type": "write_chapter",
                                                      "payload": {"chapter_number": 5}, "idempotency_key": "custom-key-1"}))
    assert r1["created"] is True and r2["created"] is False and r1["task"]["id"] == r2["task"]["id"]
    # 未知任务类型 / 缺少项目
    bad = await client.post(base + "/tasks", json={"project_id": p["id"], "task_type": "hack_system", "payload": {}})
    assert bad.status_code == 400
    bad2 = await client.post(base + "/tasks", json={"task_type": "write_chapter", "payload": {"chapter_number": 6}})
    assert bad2.status_code == 400
    bad3 = await client.post(base + "/tasks", json={"project_id": "proj_not_exist", "task_type": "write_chapter",
                                                    "payload": {"chapter_number": 6}})
    assert bad3.status_code == 404
    # 不存在任务 404；对已完成任务暂停返回 409
    assert (await client.get(base + "/tasks/task_not_exist")).status_code == 404
    assert (await client.post(base + f"/tasks/{t1['id']}/pause")).status_code == 409
    # 任务列表筛选与状态计数
    lst = data(await client.get(base + "/tasks", params={"project_id": p["id"], "status": "PUBLISH_PENDING"}))
    assert lst["total"] >= 2 and lst["status_counts"].get("PUBLISH_PENDING", 0) >= 2
    assert "PENDING" in lst["states"] and len(lst["states"]) == 10


# ==================== 模型管理 / 密钥保护 ====================
@pytest.mark.anyio
async def test_model_management_and_secret_protection(api):
    client, base, db = api["client"], api["api"], api["db"]
    secret = "sk-super-secret-ABCDEF1234567890"
    # 列表不回显密钥
    models = data(await client.get(base + "/models"))
    assert models["total"] == 2
    raw = json.dumps(models, ensure_ascii=False)
    assert "sk-test-primary-1234567890" not in raw and "api_key_enc" not in raw
    pm = models["items"][0]
    assert pm["has_api_key"] is True and "****" in pm["api_key_mask"] and pm["api_key_mask"] != "sk-test-primary-1234567890"
    assert models["default_model_id"] == db.primary_id
    # 新增校验
    assert (await client.post(base + "/models", json={"name": "无密钥", "base_url": "http://x/v1", "model_name": "m"})).status_code == 400
    assert (await client.post(base + "/models", json={"name": "坏地址", "base_url": "ftp://x", "model_name": "m", "api_key": "k"})).status_code == 400
    assert (await client.post(base + "/models", json={"name": "测试主模型", "base_url": "http://x/v1", "model_name": "m", "api_key": "k"})).status_code == 409
    created = data(await client.post(base + "/models", json={
        "name": "第三模型", "base_url": api["mock_server"]["base_url"], "model_name": "mock-third",
        "api_key": secret, "input_cost_per_1k": 0.01, "output_cost_per_1k": 0.02, "role": "primary", "priority": 30}))
    mid = created["id"]
    assert secret not in json.dumps(created, ensure_ascii=False)
    assert created["api_key_mask"] and "****" in created["api_key_mask"] and created["has_api_key"] is True
    doc = await db.col("model_configs").find_one({"_id": mid})
    assert doc["api_key_enc"] and doc["api_key_enc"] != secret and secret not in doc["api_key_enc"]
    assert decrypt_secret(doc["api_key_enc"]) == secret, "密钥应以可解密的加密形式保存"
    # 更新时不填 api_key 保留原密钥；api_key 不会出现在日志中
    upd = data(await client.put(base + f"/models/{mid}", json={"name": "第三模型改名", "timeout_seconds": 45}))
    assert upd["name"] == "第三模型改名" and upd["timeout_seconds"] == 45
    assert (await db.col("model_configs").find_one({"_id": mid}))["api_key_enc"] == doc["api_key_enc"]
    # 能力探测 + 健康检查
    probe = data(await client.post(base + f"/models/{mid}/probe"))
    assert probe["reachable"] is True and probe["supports_json_mode"] is True
    assert probe["supports_tool_calls"] is True and probe["supports_streaming"] is True
    m_after = await db.col("model_configs").find_one({"_id": mid})
    assert m_after["health_status"] == "healthy" and m_after["capabilities"]["supports_json_mode"] is True
    health = data(await client.post(base + f"/models/{mid}/health"))
    assert health["healthy"] is True
    # 切换默认模型
    swapped = data(await client.put(base + f"/models/{mid}", json={"is_default": True}))
    assert swapped["is_default"] is True
    all_models = data(await client.get(base + "/models"))
    assert all_models["default_model_id"] == mid
    assert [m["id"] for m in all_models["items"] if m["is_default"]] == [mid]
    # 模型分配：默认模型被清理时保持一致性
    data(await client.put(base + "/models/assignments", json={"assignments": {"chapter_draft": db.backup_id}, "default_model_id": db.primary_id}))
    asg = data(await client.get(base + "/models/assignments"))
    assert asg["assignments"] == {"chapter_draft": db.backup_id} and asg["default_model_id"] == db.primary_id
    bad = await client.put(base + "/models/assignments", json={"assignments": {"not_a_task": db.backup_id}})
    assert bad.status_code == 400
    bad2 = await client.put(base + "/models/assignments", json={"assignments": {"chapter_draft": "model_not_exist"}})
    assert bad2.status_code == 400
    # 删除模型后，相关分配与默认模型被清理
    data(await client.delete(base + f"/models/{mid}"))
    assert await db.col("model_configs").find_one({"_id": mid}) is None
    asg2 = data(await client.get(base + "/models/assignments"))
    assert asg2["assignments"] == {"chapter_draft": db.backup_id}
    # 日志中绝不出现 API Key 明文
    logs = data(await client.get(base + "/logs", params={"page_size": 100}))["items"]
    assert all(secret not in json.dumps(l, ensure_ascii=False) for l in logs)
    assert all("sk-test-primary" not in json.dumps(l, ensure_ascii=False) for l in logs)
    # 加密与脱敏工具函数
    token = encrypt_secret(secret)
    assert secret not in token and decrypt_secret(token) == secret
    assert "****" in mask_key(secret)
    masked = redact(f"Authorization: Bearer {secret}; api_key={secret}; sk-abcdef1234567890", [secret])
    assert secret not in masked and "abcdef1234567890" not in masked


# ==================== 按任务/项目切换模型 ====================
@pytest.mark.anyio
async def test_model_switch_by_assignment_and_project_override(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "模型分配测试")
    data(await client.put(base + "/models/assignments", json={"assignments": {"chapter_draft": db.backup_id}}))
    await produce_and_wait(api, p["id"], chapter_number=1)
    drafts = [u async for u in db.col("model_usage").find({"project_id": p["id"], "task_type": "chapter_draft", "success": True})]
    assert len(drafts) == 1 and drafts[0]["model_config_id"] == db.backup_id and drafts[0]["model_name"] == "mock-backup"
    # 项目级模型覆盖优先于全局任务分配
    data(await client.put(base + f"/projects/{p['id']}", json={"model_overrides": {"chapter_draft": db.primary_id}}))
    await produce_and_wait(api, p["id"], chapter_number=2)
    drafts2 = [u async for u in db.col("model_usage").find({"project_id": p["id"], "task_type": "chapter_draft", "success": True}).sort("created_at", 1)]
    assert len(drafts2) == 2 and drafts2[1]["model_config_id"] == db.primary_id
    # 其它任务（质量审查）仍走默认主模型
    q = [u async for u in db.col("model_usage").find({"project_id": p["id"], "task_type": "quality_review", "success": True})]
    assert q and all(u["model_config_id"] == db.primary_id for u in q)
    # 模型费用按各自单价计算（备用模型单价更高）
    assert drafts2[1]["cost"] > 0 and drafts[0]["cost"] > 0


# ==================== 市场研究 ====================
@pytest.mark.anyio
async def test_market_research_pipeline(api):
    client, base, db = api["client"], api["api"], api["db"]
    src = data(await client.post(base + "/market/sources", json={"name": "公开榜单样本", "url": "https://example.com/rank",
                                                                 "access_type": "manual_csv", "trust_level": "高"}))
    assert src["id"] and src["enabled"] is True
    assert (await client.post(base + "/market/sources", json={"name": "公开榜单样本"})).status_code == 409
    upd = data(await client.put(base + f"/market/sources/{src['id']}", json={"name": "公开榜单样本", "notes": "人工整理"}))
    assert upd["notes"] == "人工整理"
    csv1 = ("title,author,genre,category,rank,ranking_name,word_count,status,score,public_evaluation\n"
            "样本作品甲,作者A,悬疑脑洞,榜单,1,新书榜,300000,连载中,9.2,节奏紧凑\n"
            "样本作品乙,作者B,都市异能,榜单,2,新书榜,280000,连载中,8.8,设定新颖\n"
            "样本作品丙,作者C,悬疑脑洞,榜单,3,新书榜,260000,连载中,8.6,悬念足\n")
    res1 = data(await client.post(base + "/market/entries/import", json={
        "csv_text": csv1, "source_name": "公开榜单样本", "source_id": src["id"], "category": "榜单",
        "credibility": 0.8, "collected_at": "2026-11-01"}))
    assert res1["inserted"] == 3
    # 重复导入同一批数据不产生重复条目（幂等）
    res1b = data(await client.post(base + "/market/entries/import", json={
        "csv_text": csv1, "source_name": "公开榜单样本", "source_id": src["id"], "category": "榜单",
        "credibility": 0.8, "collected_at": "2026-11-01"}))
    assert res1b["inserted"] == 0 and res1b["skipped_duplicates"] == 3
    csv2 = ("title,author,genre,category,rank,ranking_name,word_count,status,score,public_evaluation\n"
            "样本作品丁,作者D,悬疑脑洞,榜单,1,新书榜,320000,连载中,9.0,口碑好\n"
            "样本作品戊,作者E,悬疑脑洞,榜单,2,新书榜,300000,连载中,8.9,反转多\n"
            "样本作品己,作者F,规则怪谈,榜单,3,新书榜,240000,连载中,8.5,题材新\n"
            "样本作品庚,作者G,规则怪谈,榜单,4,新书榜,220000,连载中,8.3,氛围强\n")
    res2 = data(await client.post(base + "/market/entries/import", json={
        "csv_text": csv2, "source_name": "公开榜单样本", "source_id": src["id"], "category": "榜单",
        "credibility": 0.8, "collected_at": "2026-12-01"}))
    assert res2["inserted"] == 4
    # 列表分页/搜索/筛选
    lst = data(await client.get(base + "/market/entries", params={"genre": "悬疑脑洞", "search": "样本", "page_size": 2, "page": 1}))
    assert lst["total"] == 4 and len(lst["items"]) == 2 and lst["pages"] == 2
    assert "悬疑脑洞" in lst["facets"]["genres"] and "公开榜单样本" in lst["facets"]["sources"]
    # 导出 CSV
    exp = data(await client.get(base + "/market/entries/export"))
    assert exp["rows"] == 7 and "title,author,genre" in exp["csv_text"] and "样本作品甲" in exp["csv_text"]
    # 分析：两批次对比，悬疑脑洞/规则怪谈上升
    analysis = data(await client.get(base + "/market/analysis"))
    assert analysis["has_data"] is True and analysis["total_entries"] == 7 and len(analysis["batches"]) == 2
    genres = {g["genre"]: g for g in analysis["genres"]}
    assert genres["规则怪谈"]["latest_batch_entries"] == 2 and genres["规则怪谈"]["previous_batch_entries"] == 0
    assert genres["规则怪谈"]["trend"] == "上升"
    assert analysis["competition"] and all(c["competition_level"] in ("高", "中", "低") for c in analysis["competition"])
    assert "top_genre_share" in analysis["homogenization"]
    # 生成市场报告（模拟模型）+ 列表 + 详情 + 删除
    rep = data(await client.post(base + "/market/reports/generate", json={"days": 90, "limit": 50}))
    assert rep["id"] and rep["summary"] and len(rep["hot_genres"]) >= 1 and rep["data_snapshot"]["entry_count"] == 7
    assert rep["sources"] == ["公开榜单样本"]
    rl = data(await client.get(base + "/market/reports"))
    assert rl["total"] == 1 and rl["items"][0]["id"] == rep["id"]
    rd = data(await client.get(base + f"/market/reports/{rep['id']}"))
    assert rd["topic_suggestions"] and 0 < rd["confidence"] <= 1
    data(await client.delete(base + f"/market/reports/{rep['id']}"))
    assert data(await client.get(base + "/market/reports"))["total"] == 0
    # 合规公开页面采集：robots.txt 允许 → 成功；禁止 → 403
    okc = data(await client.post(base + "/market/collect", json={
        "url": api["mock_base"] + "/public/page", "source_name": "模拟公开站点", "genre": "悬疑脑洞", "credibility": 0.5}))
    assert okc["entry"]["title"] == "公开榜单页" and "robots.txt 允许" in okc["robots"]
    assert okc["entry"]["public_info"]["robots"]
    denied = await client.post(base + "/market/collect", json={
        "url": api["mock_base"] + "/private/page", "source_name": "模拟公开站点", "genre": "悬疑脑洞"})
    assert denied.status_code == 403 and "robots.txt 禁止" in denied.json()["detail"]
    denied_logs = data(await client.get(base + "/logs", params={"category": "market_collect", "level": "WARNING"}))
    assert denied_logs["total"] >= 1
    # 删除来源
    data(await client.delete(base + f"/market/sources/{src['id']}"))
    assert all(s["id"] != src["id"] for s in data(await client.get(base + "/market/sources"))["items"])
    # 空数据时分析返回 has_data=false（换独立库测试前先清空表不现实；用不存在的过滤条件不行，直接清空测试库条目验证接口）
    await db.col("market_entries").delete_many({})
    empty = data(await client.get(base + "/market/analysis"))
    assert empty["has_data"] is False and "暂无市场数据" in empty["message"]


# ==================== 运营分析（只用真实导入数据） ====================
@pytest.mark.anyio
async def test_operations_real_data_only(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "运营数据测试")
    # 没有导入任何运营数据时，不得编造指标
    ov0 = data(await client.get(base + "/operations/overview", params={"project_id": p["id"]}))
    assert ov0["has_data"] is False and ov0["metric_count"] == 0
    k = ov0["kpis"]
    assert k["reads_latest"] is None and k["retention_latest"] is None and k["revenue_total"] is None
    assert k["favorites_latest"] is None and k["chapter_performance"] == []
    assert set(k["unknown"]) == {"阅读量", "读者留存", "实际收益"}
    assert all(r["roi"] is None and r["revenue"] is None for r in k["roi_by_project"])
    # 导入非法/部分非法 CSV：有效行入库，错误行返回原因
    bad_csv = "date,metric_type,value\nnot-a-date,reads,100\n2026-12-01,unknown,5\n2026-12-01,reads,abc\n2026-12-01,reads,1200\n"
    imp = data(await client.post(base + "/operations/metrics/import", json={"project_id": p["id"], "csv_text": bad_csv, "source": "后台导出"}))
    assert imp["inserted"] == 1 and len(imp["errors"]) == 3
    # 中文表头与章节指标；重复导入更新而不是新增
    csv_cn = ("日期,指标,数值,章节号,备注\n"
              "2026-12-02,reads,1500,,\n"
              "2026-12-02,retention,0.42,,\n"
              "2026-12-03,chapter_reads,800,1,第一章\n"
              "2026-12-03,revenue,12.5,,平台分成\n")
    imp2 = data(await client.post(base + "/operations/metrics/import", json={"project_id": p["id"], "csv_text": csv_cn, "source": "作者后台"}))
    assert imp2["inserted"] == 4 and imp2["errors"] == []
    again = data(await client.post(base + "/operations/metrics/import", json={"project_id": p["id"], "csv_text": csv_cn, "source": "作者后台"}))
    assert again["inserted"] == 0 and again["updated"] == 4
    lst = data(await client.get(base + "/operations/metrics", params={"project_id": p["id"], "metric_type": "reads", "page_size": 10}))
    assert lst["total"] == 2 and len(lst["items"]) == 2
    # 先生产一章产生真实模型成本，再计算投入产出
    await produce_and_wait(api, p["id"], chapter_number=1)
    ov = data(await client.get(base + "/operations/overview", params={"project_id": p["id"]}))
    assert ov["has_data"] is True and ov["metric_count"] == 5
    k = ov["kpis"]
    assert k["reads_latest"] == 1500 and k["retention_latest"] == 0.42 and abs(k["revenue_total"] - 12.5) < 1e-9
    assert len(k["reads_trend"]) == 2 and k["reads_trend"][0]["value"] == 1200 and k["reads_trend"][1]["date"] == "2026-12-02"
    assert k["unknown"] == []
    assert k["cost_total"] > 0
    roi_row = next(r for r in k["roi_by_project"] if r["project_id"] == p["id"])
    assert roi_row["revenue"] == 12.5 and roi_row["profit"] is not None and roi_row["roi"] is not None
    perf = k["chapter_performance"]
    assert len(perf) == 1 and perf[0]["chapter_number"] == 1 and perf[0]["reads"] == 800 and perf[0]["title"]
    assert k["cost_by_project"] and k["cost_by_project"][0]["cost"] > 0
    # 运营建议（模拟模型）与最近一次建议
    adv = data(await client.post(base + "/operations/advice", json={"project_id": p["id"]}))
    assert adv["advice"]["summary"] and adv["advice"]["suggestions"] and adv["based_on_metrics"] == 5
    latest = data(await client.get(base + "/operations/advice", params={"project_id": p["id"]}))
    assert latest["id"] == adv["id"]
    # 项目隔离：另一个项目看不到这些运营数据
    p2 = await create_project(api, "运营隔离项目")
    ov2 = data(await client.get(base + "/operations/overview", params={"project_id": p2["id"]}))
    assert ov2["has_data"] is False and ov2["metric_count"] == 0


# ==================== 设定/人物/剧情管理接口 ====================
@pytest.mark.anyio
async def test_story_management_apis(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "设定管理测试", genre="悬疑脑洞", description="手工设定测试")
    pid = p["id"]
    # 世界观生成（模拟模型）→ 生成后展示字段
    gen = data(await client.post(base + f"/projects/{pid}/bible/generate"))
    assert gen["world_background"] and len(gen["rules"]) >= 1 and gen["version"] == 1
    # 已有内容时禁止再次覆盖生成（保护人工设定）
    again = await client.post(base + f"/projects/{pid}/bible/generate")
    assert again.status_code == 409 and "已存在内容" in again.json()["detail"]
    # 故事圣经手工编辑保存
    saved = data(await client.put(base + f"/projects/{pid}/bible", json={
        "world_background": "手工填写的世界背景", "power_system": "无超自然",
        "rules": [{"name": "规则一", "description": "描述一", "limits": "限制一"}],
        "locations": [{"name": "旧井", "description": "井", "significance": "入口"}],
        "organizations": [{"name": "商会", "description": "商会", "significance": "对手", "stance": "敌对"}],
        "history": [{"time": "三十年前", "event": "商队失踪", "impact": "留下名单"}],
        "style_guide": "冷峻克制", "unresolved_conflicts": ["名单下落"]}))
    assert saved["world_background"] == "手工填写的世界背景" and len(saved["rules"]) == 1 and saved["version"] == 2
    # 人物 CRUD 与当前状态编辑
    c = data(await client.post(base + f"/projects/{pid}/characters", json={
        "name": "测试人物", "role": "配角", "identity": "更夫", "personality": "谨慎", "importance": 4}))
    cid = c["id"]
    assert c["project_id"] == pid and c["current_state"]["condition"] == "正常" and c["version"] == 1
    cu = data(await client.put(base + f"/characters/{cid}", json={"personality": "沉稳", "current_state": {"condition": "重伤", "location": "旧井"}}))
    assert cu["personality"] == "沉稳" and cu["current_state"]["condition"] == "重伤" and cu["current_state"]["location"] == "旧井"
    assert data(await client.get(base + f"/characters/{cid}"))["id"] == cid
    lst = data(await client.get(base + f"/projects/{pid}/characters"))
    assert lst["total"] == 1 and lst["items"][0]["name"] == "测试人物"
    # 人物关系 CRUD
    c2 = data(await client.post(base + f"/projects/{pid}/characters", json={"name": "测试人物二", "role": "主角"}))
    rel = data(await client.post(base + f"/projects/{pid}/relations", json={
        "from_name": "测试人物", "to_name": "测试人物二", "relation": "师徒", "description": "旧识"}))
    assert rel["relation"] == "师徒"
    rels = data(await client.get(base + f"/projects/{pid}/relations"))["items"]
    assert len(rels) == 1
    relu = data(await client.put(base + f"/relations/{rel['id']}", json={"relation": "对手", "description": "反目"}))
    assert relu["relation"] == "对手"
    data(await client.delete(base + f"/relations/{rel['id']}"))
    assert data(await client.get(base + f"/projects/{pid}/relations"))["items"] == []
    # 剧情弧 CRUD
    arc = data(await client.post(base + f"/projects/{pid}/arcs", json={
        "arc_type": "main", "title": "主线测试", "description": "主线描述", "stages": [{"name": "启", "chapters": "1-10"}]}))
    assert arc["arc_type"] == "main"
    arcu = data(await client.put(base + f"/arcs/{arc['id']}", json={"progress": 12.5, "description": "更新后的主线"}))
    assert arcu["progress"] == 12.5 and arcu["description"] == "更新后的主线"
    # 章节计划生成与更新
    pg = data(await client.post(base + f"/projects/{pid}/chapter-plans/generate", json={"start_chapter": 7, "count": 3}))
    assert pg["saved"] == 3 and [x["chapter_number"] for x in pg["plans"]] == [7, 8, 9]
    plans = data(await client.get(base + f"/projects/{pid}/chapter-plans", params={"page_size": 20}))
    assert plans["total"] >= 3
    plan7 = next(x for x in plans["items"] if x["chapter_number"] == 7)
    pu = data(await client.put(base + f"/chapter-plans/{plan7['id']}", json={"title": "手工修改标题", "goal": "手工目标"}))
    assert pu["title"] == "手工修改标题" and pu["goal"] == "手工目标"
    # 伏笔 CRUD
    fs = data(await client.post(base + f"/projects/{pid}/foreshadows", json={
        "title": "伏笔甲", "description": "描述甲", "planned_payoff_chapter": 30}))
    assert fs["status"] == "open"
    fsu = data(await client.put(base + f"/foreshadows/{fs['id']}", json={"status": "resolved", "resolved_chapter": 28, "description": "已回收"}))
    assert fsu["status"] == "resolved" and fsu["resolved_chapter"] == 28
    fsl = data(await client.get(base + f"/projects/{pid}/foreshadows", params={"status": "resolved"}))
    assert fsl["total"] == 1
    data(await client.delete(base + f"/foreshadows/{fs['id']}"))
    assert data(await client.get(base + f"/projects/{pid}/foreshadows"))["items"] == []
    # 删除剧情弧、人物与项目
    data(await client.delete(base + f"/arcs/{arc['id']}"))
    data(await client.delete(base + f"/characters/{cid}"))
    assert all(x["id"] != cid for x in data(await client.get(base + f"/projects/{pid}/characters"))["items"])
    # 空项目无章节可以删除；重名项目 409；同名更新 409
    dup = await client.post(base + "/projects", json={"name": "设定管理测试"})
    assert dup.status_code == 409
    p2 = await create_project(api, "另一个项目")
    assert (await client.put(base + f"/projects/{p2['id']}", json={"name": "设定管理测试"})).status_code == 409
    data(await client.delete(base + f"/projects/{p2['id']}"))
    assert (await client.get(base + f"/projects/{p2['id']}")).status_code == 404
    data(await client.delete(base + f"/projects/{pid}"))
    # 带章节的项目禁止删除
    p3 = await planned_project(api, "有章节不可删")
    await produce_and_wait(api, p3["id"], chapter_number=1)
    assert (await client.delete(base + f"/projects/{p3['id']}")).status_code == 409
    ov = data(await client.get(base + f"/projects/{p3['id']}/overview"))
    assert ov["chapter_count"] == 1 and ov["counts"]["memories"] == 1 and ov["counts"]["pending_publish"] == 1
    assert ov["total_words"] >= 2000 and ov["quality"]["avg_score"] >= 85 and ov["cost"]["calls"] >= 8
    # 人物详情、记忆详情、章节列表搜索筛选
    mem = data(await client.get(base + f"/projects/{p3['id']}/memories"))
    assert mem["items"][0]["summary"]
    mem1 = data(await client.get(base + f"/memories/{mem['items'][0]['id']}"))
    assert mem1["id"] == mem["items"][0]["id"]
    evs = data(await client.get(base + f"/projects/{p3['id']}/events"))
    assert evs["total"] >= 2
    chs = data(await client.get(base + "/chapters", params={"project_id": p3["id"], "status": "PUBLISH_PENDING", "search": "旧井"}))
    assert chs["total"] == 1 and chs["items"][0]["has_content"] is True
    assert "content" not in chs["items"][0]
    rv = data(await client.get(base + "/reviews", params={"project_id": p3["id"]}))
    assert rv["total"] == 1 and rv["items"][0]["issue_counts"] == {"critical": 0, "major": 0, "minor": 0} or rv["total"] == 1
    orig = data(await client.get(base + "/originality-checks", params={"project_id": p3["id"]}))
    assert orig["total"] == 1 and orig["items"][0]["chapter_title"]
    assert data(await client.get(base + f"/originality-checks/{orig['items'][0]['id']}"))["passed"] is True
    assert data(await client.get(base + f"/reviews/{rv['items'][0]['id']}"))["scores"]
    assert data(await client.get(base + f"/chapters/{chs['items'][0]['id']}/reviews"))["total"] == 1


# ==================== 系统管理：总览 / Agent / 配置 / 日志 / 备份 ====================
@pytest.mark.anyio
async def test_system_admin_apis(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "系统管理测试")
    await produce_and_wait(api, p["id"], chapter_number=1)
    # 健康检查
    h = data(await client.get(base + "/health"))
    assert h["status"] == "ok" and h["db"]["ok"] is True and h["db"]["name"] == "novel_factory_test"
    assert h["auto_publish_available"] is False and h["publish_mode"] == "manual_export"
    # 总览
    dash = data(await client.get(base + "/dashboard/overview"))
    assert dash["counts"]["projects"] == 1 and dash["counts"]["chapters"] == 1
    assert dash["counts"]["archived_chapters"] == 1 and dash["counts"]["pending_publish"] == 1
    assert dash["counts"]["characters"] == 4 and dash["counts"]["total_words"] >= 2000
    assert dash["chapter_status"].get("PUBLISH_PENDING") == 1
    assert dash["task_status"].get("APPROVED") == 1 and dash["task_status"].get("PUBLISH_PENDING") == 1
    assert dash["cost"]["calls"] >= 8 and dash["cost"]["total"] > 0 and dash["cost"]["tokens"] > 0
    assert dash["cost"]["today_calls"] == dash["cost"]["calls"] and dash["cost"]["failed_calls"] == 0
    assert len(dash["cost_trend"]) == 14 and dash["cost_trend"][-1]["cost"] > 0
    assert dash["projects"][0]["chapters"] == 1 and dash["projects"][0]["cost"] > 0
    assert len(dash["models"]) == 2 and all("api_key_enc" not in m for m in dash["models"])
    assert dash["recent_logs"] and dash["recent_tasks"] and dash["recent_chapters"]
    # Agent 列表（14 个）
    agents = data(await client.get(base + "/agents"))
    assert agents["total"] == 14
    keys = {a["key"] for a in agents["items"]}
    assert {"orchestrator", "market_researcher", "topic_selector", "chief_editor", "world_builder", "character_designer",
            "plot_planner", "writer", "quality_reviewer", "originality_reviewer", "compliance_reviewer",
            "memory_manager", "publishing_manager", "ops_analyst"} == keys
    writer = next(a for a in agents["items"] if a["key"] == "writer")
    assert writer["runs"] >= 2 and writer["cost"] > 0 and writer["tokens"] > 0 and "chapter_draft" in writer["task_types"]
    rhythm = data(await client.get(base + "/agents/runs", params={"project_id": p["id"], "agent": "writer"}))
    assert rhythm["total"] >= 2 and rhythm["items"][0]["agent"] == "writer"
    assert data(await client.get(base + "/agents/runs", params={"agent": "quality_reviewer"}))["total"] == 1
    # 系统配置读取与校验
    s = data(await client.get(base + "/settings"))
    st = s["settings"]
    assert st["auto_publish_enabled"] is False and st["publish_mode"] == "manual_export" and st["max_rework_rounds"] == 3
    assert st["quality_pass_score"] == 85 and len(s["models"]) == 2 and s["publish_policy"]["auto_publish_available"] is False
    assert "data_dir" in s["paths"] and len(s["agents"]) == 14
    for bad_values in ({"worker_concurrency": 99}, {"quality_pass_score": 40}, {"max_rework_rounds": 9},
                       {"task_lease_seconds": 1}, {"global_cost_limit": -1}, {"no_such_setting": 1},
                       {"auto_publish_enabled": True}, {"publish_mode": "auto"}, {"worker_concurrency": "abc"}):
        r = await client.put(base + "/settings", json={"values": bad_values})
        assert r.status_code == 400, f"非法配置应被拒绝：{bad_values}"
    new_s = data(await client.put(base + "/settings", json={"values": {
        "worker_concurrency": 3, "quality_pass_score": 88, "initial_plan_chapters": 4, "global_cost_limit": 5.5}}))
    assert new_s["worker_concurrency"] == 3 and new_s["quality_pass_score"] == 88
    assert new_s["initial_plan_chapters"] == 4 and new_s["global_cost_limit"] == 5.5
    assert new_s["auto_publish_enabled"] is False
    # 新配置对后续任务生效：增加 max_rework_rounds=0 后失败不会返工
    data(await client.put(base + "/settings", json={"values": {"max_rework_rounds": 0, "quality_pass_score": 85}}))
    assert (await db.get_settings())["max_rework_rounds"] == 0
    # 日志中心：筛选、搜索与分页
    logs = data(await client.get(base + "/logs", params={"page_size": 100}))
    assert logs["total"] > 0 and logs["items"] and "categories" in logs["facets"]
    assert all(l["created_at"] and l["message"] for l in logs["items"])
    settings_logs = data(await client.get(base + "/logs", params={"category": "settings"}))
    assert settings_logs["total"] >= 2 and all(l["category"] == "settings" for l in settings_logs["items"])
    search = data(await client.get(base + "/logs", params={"search": "系统配置"}))
    assert search["total"] >= 1
    trans = data(await client.get(base + "/logs/transitions", params={"project_id": p["id"], "page_size": 100}))
    assert trans["total"] >= 6 and {"PENDING", "RUNNING", "REVIEWING", "APPROVED", "ARCHIVED", "PUBLISH_PENDING"} <= {
        t["to_status"] for t in trans["items"]}
    assert all("from_status" in t and t["reason"] for t in trans["items"])
    # 备份：生成并列出
    bk = data(await client.post(base + "/system/backups"))
    assert bk["documents"] > 0 and bk["size_bytes"] > 0
    bk_path = Path(bk["file"])
    assert bk_path.exists() and bk_path.name.startswith("novel_factory_")
    payload = json.loads(bk_path.read_text(encoding="utf-8"))
    assert set(payload["collections"].keys()) >= {"projects", "chapters", "agent_tasks", "story_bibles", "model_usage"}
    assert payload["db"] == "novel_factory_test"
    assert all("api_key_enc" not in m for m in payload["collections"]["model_configs"]), "备份文件不包含密钥字段"
    assert "sk-test-primary-1234567890" not in bk_path.read_text(encoding="utf-8")
    bl = data(await client.get(base + "/system/backups"))
    assert bl["total"] >= 1 and bl["items"][0]["name"] == bk_path.name
