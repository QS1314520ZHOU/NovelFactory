"""交接清单回归测试（docs/07 落地）：thinking_mode、超时默认、质量收敛与单维度护栏、
自动续写有界、失败 usage 估算、正文首句残缺。全部在 novel_factory_test + mock 上。"""
from __future__ import annotations

import pytest

from app import config
from app.agents import _strip_overlap, parse_plain_chapter
from app.checks import check_opening_completeness, quality_heuristics
from app.llm import _do_request, call_llm, thinking_body
from app.production import (enqueue_task, evaluate_originality, evaluate_quality,
                            maybe_auto_continue, process_auto_continue_pending,
                            stop_auto_continue)
from helpers import (create_project, data, planned_project, produce_and_wait,
                     run_worker, set_settings)
from mock_llm import STATE, clean_content

DIMS = ["plot_advance", "character", "language", "scene_detail", "readability", "coherence"]


def _scores(v=92, **over):
    s = {k: v for k in DIMS}
    s.update(over)
    return s


# ---------- 1. thinking_mode ----------
def test_thinking_body_modes():
    # mimo auto 默认 disabled
    assert thinking_body({}, "mimo-v2.6-flash") == {"type": "disabled"}
    assert thinking_body({"thinking_mode": "auto"}, "mimo-v2.6-pro") == {"type": "disabled"}
    # 显式 enabled 覆盖 mimo 默认（显式下发 enabled，不靠网关默认）
    assert thinking_body({"thinking_mode": "enabled"}, "mimo-v2.6-pro") == {"type": "enabled"}
    # 非 mimo auto 不发
    assert thinking_body({}, "gpt-x") is None
    assert thinking_body({"thinking_mode": "auto"}, "qwen-max") is None
    # 显式 disabled 非 mimo 也发
    assert thinking_body({"thinking_mode": "disabled"}, "gpt-x") == {"type": "disabled"}
    # 兼容旧 enable_thinking=true
    assert thinking_body({"enable_thinking": True}, "mimo-v2.6-flash") == {"type": "enabled"}
    assert thinking_body({"thinking_mode": "auto", "enable_thinking": True}, "gpt-x") == {"type": "enabled"}
    # 显式新字段优先于旧字段
    assert thinking_body({"thinking_mode": "disabled", "enable_thinking": True},
                         "mimo-v2.6-flash") == {"type": "disabled"}
    # 非法值按 auto
    assert thinking_body({"thinking_mode": "bogus"}, "gpt-x") is None


@pytest.mark.anyio
async def test_thinking_400_retry_without_param(api):
    db = api["db"]
    # 主模型改为 mimo 名 + 网关拒绝 thinking 参数：应去参在同一模型重试成功，不切备用
    await db.col("model_configs").update_one(
        {"_id": db.primary_id}, {"$set": {"model_name": "mimo-v2.6-flash"}})
    STATE.reject_thinking_models = {"mimo-v2.6-flash"}
    res = await call_llm(db, task_type="chapter_draft", agent="writer",
                         messages=[{"role": "user", "content": "请只回复：OK"}])
    assert res["content"] == "OK"
    assert res["model_name"] == "mimo-v2.6-flash" and res["fallback_from"] is None
    bodies = [b for b in STATE.bodies if b.get("model") == "mimo-v2.6-flash"]
    assert len(bodies) == 2
    assert bodies[0].get("thinking") == {"type": "disabled"}
    assert "thinking" not in bodies[1]
    # 只记一条成功用量（400 去参重试不单独落账、不消耗整链）
    usage = [u async for u in db.col("model_usage").find({})]
    assert len(usage) == 1 and usage[0]["success"] is True and usage[0]["estimated"] is False


@pytest.mark.anyio
async def test_reasoning_effort_sent_and_400_retry_without_param(api):
    db = api["db"]
    # reasoning_effort=none 应下发；网关拒绝该可选参数时去参同模型重试，不切备用
    await db.col("model_configs").update_one(
        {"_id": db.primary_id}, {"$set": {"reasoning_effort": "none"}})
    STATE.reject_reasoning_effort_models = {"mock-primary"}
    res = await call_llm(db, task_type="chapter_draft", agent="writer",
                         messages=[{"role": "user", "content": "请只回复：OK"}])
    assert res["content"] == "OK"
    assert res["model_name"] == "mock-primary" and res["fallback_from"] is None
    bodies = [b for b in STATE.bodies if b.get("model") == "mock-primary"]
    assert len(bodies) == 2
    assert bodies[0].get("reasoning_effort") == "none"
    assert "reasoning_effort" not in bodies[1] and "thinking" not in bodies[1]
    # API 校验：非法枚举 422，合法值可存取
    client, base = api["client"], api["api"]
    r = await client.post(base + "/models", json={
        "name": "推理强度测试模型", "base_url": api["mock_server"]["base_url"],
        "model_name": "mock-primary", "api_key": "sk-test-123456",
        "reasoning_effort": "bogus"})
    assert r.status_code == 422
    m = data(await client.post(base + "/models", json={
        "name": "推理强度测试模型", "base_url": api["mock_server"]["base_url"],
        "model_name": "mock-primary", "api_key": "sk-test-123456",
        "reasoning_effort": "none"}))
    assert m["reasoning_effort"] == "none"


@pytest.mark.anyio
async def test_anthropic_never_sends_thinking(api, monkeypatch):
    import app.llm as llm
    captured = {}

    class FakeResp:
        status_code = 200
        headers = {}
        text = "{}"

        def json(self):
            return {"content": [{"type": "text", "text": "OK"}],
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                    "stop_reason": "end_turn"}

    class FakeClient:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["body"] = json
            return FakeResp()

        def stream(self, method, url, json=None, headers=None):
            captured["url"] = url
            captured["body"] = json
            outer = self

            class _Stream:
                status_code = 200
                headers = {}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def aiter_bytes(self):
                    yield b'{"content": [{"type": "text", "text": "OK"}], "usage": {"input_tokens": 3, "output_tokens": 2}, "stop_reason": "end_turn"}'

            return _Stream()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    cfg = {"provider_type": "anthropic", "base_url": "https://api.example.com",
           "model_name": "claude-x", "thinking_mode": "disabled"}
    content, usage, _ = await _do_request(
        cfg, "sk-test", [{"role": "user", "content": "hi"}],
        temperature=0, max_tokens=32, json_mode=False, tools=None, timeout=5)
    assert content == "OK" and "thinking" not in captured["body"]


@pytest.mark.anyio
async def test_model_thinking_mode_api_validation(api):
    client, base = api["client"], api["api"]
    # 非法枚举 422
    r = await client.post(base + "/models", json={
        "name": "思考测试模型", "base_url": api["mock_server"]["base_url"],
        "model_name": "mimo-v2.6-flash", "api_key": "sk-test-123456",
        "thinking_mode": "bogus"})
    assert r.status_code == 422
    m = data(await client.post(base + "/models", json={
        "name": "思考测试模型", "base_url": api["mock_server"]["base_url"],
        "model_name": "mimo-v2.6-flash", "api_key": "sk-test-123456",
        "thinking_mode": "enabled"}))
    assert m["thinking_mode"] == "enabled"
    assert m["timeout_seconds"] == 300  # 新建模型默认超时 300
    m2 = data(await client.put(base + f"/models/{m['id']}", json={"thinking_mode": "disabled"}))
    assert m2["thinking_mode"] == "disabled"
    r = await client.put(base + f"/models/{m['id']}", json={"thinking_mode": "nope"})
    assert r.status_code == 422


# ---------- 2. 超时默认值 ----------
def test_timeout_defaults():
    assert config.DEFAULT_SETTINGS["task_timeout_seconds"] == 3600
    assert config.DEFAULT_SETTINGS["task_lease_seconds"] == 90
    assert config.DEFAULT_SETTINGS["quality_dimension_floor"] == 50


@pytest.mark.anyio
async def test_settings_default_task_timeout(api):
    client, base = api["client"], api["api"]
    s = data(await client.get(base + "/settings"))["settings"]
    assert s["task_timeout_seconds"] == 3600
    assert s["quality_dimension_floor"] == 50


# ---------- 3. 质量收敛 + 单维度护栏 + 原创性 ----------
def test_quality_convergence_rules():
    major = [{"type": "剧情逻辑", "severity": "major", "evidence": "x"}]
    critical = [{"type": "剧情逻辑", "severity": "critical", "evidence": "x"}]
    det_major = [{"type": "内容完整性", "severity": "major", "evidence": "字数不足"}]
    # >=85 + LLM major 通过（major 留痕由集成测试验证）
    r = evaluate_quality(scores=_scores(88), total=88, pass_score=85,
                         issues=major, det_issues=[])
    assert r["passed"] is True and r["hard_rule_failed"] is False
    # >=85 + critical 不通过
    r = evaluate_quality(scores=_scores(88), total=88, pass_score=85,
                         issues=critical, det_issues=[])
    assert r["passed"] is False and r["hard_rule_failed"] is True
    # >=85 + 确定性 major 不通过
    r = evaluate_quality(scores=_scores(88), total=88, pass_score=85,
                         issues=det_major, det_issues=det_major)
    assert r["passed"] is False and r["hard_rule_failed"] is True
    # <85 不通过
    r = evaluate_quality(scores=_scores(80), total=80, pass_score=85,
                         issues=[], det_issues=[])
    assert r["passed"] is False and r["hard_rule_failed"] is False
    # 总分达标但单维度极低（coherence 30，其余拉高）不通过
    scores = _scores(98, coherence=30)
    total = round(sum(scores.values()) / 6, 1)
    assert total >= 85
    r = evaluate_quality(scores=scores, total=total, pass_score=85,
                         issues=[], det_issues=[])
    assert r["passed"] is False and r["dimension_fail"] is True
    assert r["low_dimensions"] == [{"dimension": "coherence", "score": 30.0, "floor": 65.0}]
    # 连贯维度下限已提高到 65（二阶段审计）：50 不再通过，恰好 65 通过护栏
    scores = _scores(95, coherence=50)
    total = round(sum(scores.values()) / 6, 1)
    r = evaluate_quality(scores=scores, total=total, pass_score=85,
                         issues=[], det_issues=[])
    assert r["passed"] is False and r["dimension_fail"] is True
    scores = _scores(95, coherence=65)
    total = round(sum(scores.values()) / 6, 1)
    r = evaluate_quality(scores=scores, total=total, pass_score=85,
                         issues=[], det_issues=[])
    assert r["passed"] is True


def test_originality_rules():
    base = dict(internal_max_score=0.1, cross_max_score=0.1)
    # LLM major 不阻断
    assert evaluate_originality(risk_level="低", issues=[
        {"type": "疑似借鉴", "severity": "major"}], **base)["passed"] is True
    # 高风险阻断
    assert evaluate_originality(risk_level="高", issues=[], **base)["passed"] is False
    # critical 阻断
    assert evaluate_originality(risk_level="低", issues=[
        {"type": "疑似借鉴", "severity": "critical"}], **base)["passed"] is False
    # 确定性重复阻断
    assert evaluate_originality(risk_level="低", issues=[
        {"type": "项目内重复", "severity": "major"}], **base)["passed"] is False
    assert evaluate_originality(risk_level="低", issues=[
        {"type": "跨项目相似", "severity": "major"}], **base)["passed"] is False
    # LLM 的 minor 重复/相似提醒不阻断（风险低、相似度低时应通过）
    assert evaluate_originality(risk_level="低", issues=[
        {"type": "跨项目相似", "severity": "minor"},
        {"type": "项目内重复", "severity": "minor"}], **base)["passed"] is True
    # 相似度超阈值阻断
    assert evaluate_originality(risk_level="低", issues=[],
                                internal_max_score=0.9, cross_max_score=0.1)["passed"] is False


@pytest.mark.anyio
async def test_quality_major_passes_and_is_kept(api):
    p = await planned_project(api, "质量收敛集成")
    STATE.quality_queue = [{
        "scores": _scores(88),
        "issues": [{"type": "剧情逻辑", "severity": "major",
                    "evidence": "金额计算可优化", "location": "中段",
                    "suggestion": "核对数值"}],
        "summary": "整体达标，数值细节可优化"}]
    await produce_and_wait(api, p["id"], chapter_number=1)
    db = api["db"]
    ch = await db.col("chapters").find_one({"project_id": p["id"], "chapter_number": 1})
    assert ch["status"] == "PUBLISH_PENDING"
    rev = await db.col("reviews").find_one({"project_id": p["id"]})
    assert rev["passed"] is True and rev["hard_rule_failed"] is False
    # Qin 定版：达标 major 降 minor 留痕（保留 original_severity）
    assert any(i.get("original_severity") == "major" and i["severity"] == "minor"
               and i.get("downgraded") for i in rev["issues"]), "major 须降级留痕"
    assert rev["downgraded_major_count"] == 1


def _polished_content(chapter: int = 1) -> str:
    paras = clean_content(chapter).split("\n\n")
    paras[0] = ("天光从旧书铺的门缝里斜斜照进来，苏晚把那张泛黄的地图重新铺平，"
                "指尖在墨迹边缘停了许久，才低声说："
                "“这条暗渠的走向，和祠堂后墙的砖缝对得上。”")
    paras[1] += "屋外的脚步声由远及近，又在门槛前停住，像是有人正贴着门板听里面的动静。"
    return "\n\n".join(paras)


@pytest.mark.anyio
async def test_quality_below_88_auto_polish_and_select_better(api):
    """85 分照样通过；85~88 之间自动追加 1 轮润色，润色稿更高分且三路全过则采用。"""
    p = await planned_project(api, "低分达标自动润色选优")
    STATE.quality_queue = [
        {"scores": _scores(86), "issues": [], "summary": "达标，语言节奏可提升"},
        {"scores": _scores(90), "issues": [], "summary": "润色后语言与细节更佳"},
    ]
    STATE.revise_queue = [_polished_content(1)]
    await produce_and_wait(api, p["id"], chapter_number=1)
    db = api["db"]
    ch = await db.col("chapters").find_one({"project_id": p["id"], "chapter_number": 1})
    assert ch["status"] == "PUBLISH_PENDING"
    assert ch["version_count"] == 2
    task = await db.col("agent_tasks").find_one({
        "project_id": p["id"], "task_type": "write_chapter",
        "payload.chapter_number": 1})
    cp = task.get("checkpoint") or {}
    assert cp["soft_polish_result"]["adopted"] is True
    assert cp["soft_polish_result"]["chosen_version"] == 2
    assert cp["current_version_number"] == 2
    assert cp["last_total"] == 90
    assert task["result"]["total_score"] == 90
    final_rev = await db.col("reviews").find_one({"_id": cp["quality_review_id"]})
    assert final_rev["total"] == 90 and final_rev["passed"] is True
    assert any(x["marker"] == "polish_chapter" for x in STATE.prompts)


@pytest.mark.anyio
async def test_quality_below_88_polish_worse_keeps_original(api):
    """润色稿未通过或分数没有严格提高时，保留原达标稿，不继续返工也不降级。"""
    p = await planned_project(api, "低分达标润色未胜出")
    STATE.quality_queue = [
        {"scores": _scores(86), "issues": [], "summary": "达标"},
        {"scores": _scores(80), "issues": [], "summary": "润色后反而变差"},
    ]
    STATE.revise_queue = [_polished_content(1)]
    await produce_and_wait(api, p["id"], chapter_number=1)
    db = api["db"]
    ch = await db.col("chapters").find_one({"project_id": p["id"], "chapter_number": 1})
    assert ch["status"] == "PUBLISH_PENDING"
    task = await db.col("agent_tasks").find_one({
        "project_id": p["id"], "task_type": "write_chapter",
        "payload.chapter_number": 1})
    cp = task.get("checkpoint") or {}
    assert cp["soft_polish_result"]["adopted"] is False
    assert cp["current_version_number"] == 1
    assert cp["last_total"] == 86
    assert task["result"]["total_score"] == 86
    final_rev = await db.col("reviews").find_one({"_id": cp["quality_review_id"]})
    assert final_rev["total"] == 86 and final_rev["passed"] is True
    assert ch["content"] == clean_content(1)


@pytest.mark.anyio
async def test_continuity_major_reworks_then_auto_selects(api):
    # Qin 续定：89 分时间线 major 高分也返工；返工耗尽选优归档留痕不停人工
    await set_settings(api, {"max_rework_rounds": 1})
    p = await planned_project(api, "连续性返工集成")
    evidence = clean_content(1)[:30]
    issue = {"type": "时间线矛盾", "category": "continuity", "severity": "major",
             "evidence": evidence, "location": "开篇",
             "suggestion": "上一章深夜结尾，本章开篇午后属时间倒流，须衔接"}
    STATE.quality_queue = [
        {"scores": _scores(89), "issues": [issue], "summary": "时间倒流"},
        {"scores": _scores(89), "issues": [issue], "summary": "仍时间倒流"}]
    await produce_and_wait(api, p["id"], chapter_number=1)
    db = api["db"]
    ch = await db.col("chapters").find_one(
        {"project_id": p["id"], "chapter_number": 1})
    assert ch["status"] == "PUBLISH_PENDING"
    assert ch["auto_selected"]["reason"] == "返工上限自动选优通过"
    assert any("连续性 major" in f for f in ch["publish_risk_flags"])
    revs = await db.col("reviews").find(
        {"project_id": p["id"]}).sort("round", 1).to_list(None)
    assert len(revs) == 2  # 首审触发一轮返工，复审后耗尽选优
    assert all(r["passed"] is False and r["continuity_major_count"] == 1
               for r in revs)
    assert not any(i.get("downgraded") for r in revs for i in r["issues"])


# ---------- 4. 自动续写 ----------
@pytest.mark.anyio
async def test_auto_continue_flow_and_cap(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "自动续写集成")
    # 默认关：生产第 1 章不排第 2 章
    proj = data(await client.get(base + f"/projects/{p['id']}"))
    assert proj["auto_continue"] is False
    await produce_and_wait(api, p["id"], chapter_number=1)
    assert await db.col("agent_tasks").count_documents(
        {"project_id": p["id"], "task_type": "write_chapter",
         "payload.chapter_number": 2}) == 0
    # 开启上限 1：生产第 2 章后自动排第 3 章并跑完；第 3 章后达上限停止，不排第 4 章
    data(await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 1}))
    await produce_and_wait(api, p["id"], chapter_number=2)
    ch3 = await db.col("chapters").find_one({"project_id": p["id"], "chapter_number": 3})
    assert ch3 and ch3["status"] == "PUBLISH_PENDING"
    assert await db.col("agent_tasks").count_documents(
        {"project_id": p["id"], "task_type": "write_chapter",
         "payload.chapter_number": 4}) == 0
    proj = data(await client.get(base + f"/projects/{p['id']}"))
    assert proj["auto_continue"] is False
    assert proj["auto_continue_count"] == 1
    assert "上限" in (proj["auto_continue_stop_reason"] or "")


@pytest.mark.anyio
async def test_auto_continue_enable_kickstarts_next_chapter(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await planned_project(api, "开启自动续写即排下一章")
    await produce_and_wait(api, p["id"], chapter_number=1)
    assert await db.col("agent_tasks").count_documents(
        {"project_id": p["id"], "task_type": "write_chapter",
         "payload.chapter_number": 2}) == 0
    # 手动清一个旧的预留章号，验证开启时重置，不出现上限少计 1 章
    await db.col("projects").update_one(
        {"_id": p["id"]}, {"$set": {"auto_continue_reserved_for": 2}})
    r = await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 3})
    assert r.status_code == 200
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj["auto_continue_reserved_for"] is None
    assert (proj.get("auto_continue_pending") or {}).get("chapter_number") == 1
    await process_auto_continue_pending(db)
    task = await db.col("agent_tasks").find_one(
        {"project_id": p["id"], "task_type": "write_chapter",
         "payload.chapter_number": 2})
    assert task and task["status"] == "PENDING"
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj["auto_continue_count"] == 1
    assert proj.get("auto_continue_pending") is None


@pytest.mark.anyio
async def test_auto_continue_enable_recovers_paused_pending_task(api):
    """已存在的 PENDING 任务若 paused=True/带残留锁，开启续写必须恢复它，否则永远不领取。"""
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "开启续写恢复暂停任务", target_chapters=10)
    await db.col("chapters").insert_one({
        "_id": "chap_auto_paused_1", "project_id": p["id"], "chapter_number": 1,
        "status": "PUBLISH_PENDING", "content": "正文"})
    stale, created = await enqueue_task(
        db, p["id"], "write_chapter", {"chapter_number": 2},
        idempotency_key="auto-write:2")
    assert created
    await db.col("agent_tasks").update_one(
        {"_id": stale["_id"]},
        {"$set": {"paused": True, "locked_by": "dead-worker",
                  "execution_token": "exec_old", "attempts": 1}})
    r = await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 5})
    assert r.status_code == 200
    task = await db.col("agent_tasks").find_one({"_id": stale["_id"]})
    assert task["status"] == "PENDING" and task["paused"] is False
    assert task.get("locked_by") is None and task.get("execution_token") is None
    await process_auto_continue_pending(db)
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj.get("auto_continue_pending") is None
    task = await db.col("agent_tasks").find_one({"_id": stale["_id"]})
    assert task["status"] == "PENDING" and task["paused"] is False
    assert await db.col("agent_tasks").count_documents(
        {"project_id": p["id"], "task_type": "write_chapter",
         "payload.chapter_number": 2}) == 1, "恢复旧任务而非重复排新任务"
    # 直接走 maybe_auto_continue 也能恢复被暂停的下一章任务
    await db.col("agent_tasks").update_one(
        {"_id": stale["_id"]}, {"$set": {"paused": True}})
    resumed = await maybe_auto_continue(db, p["id"], 1)
    assert resumed and resumed["_id"] == stale["_id"]
    assert resumed["paused"] is False


@pytest.mark.anyio
async def test_auto_continue_idempotent_and_validation(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "自动续写幂等", target_chapters=10)
    # 上限校验：0 与超上限拒绝
    for bad in (0, 1001, -1):
        r = await client.put(base + f"/projects/{p['id']}", json={
            "auto_continue": True, "auto_continue_max_chapters": bad})
        assert r.status_code == 422, bad
    data(await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 5}))
    await db.col("chapters").insert_one({
        "_id": "chap_auto_1", "project_id": p["id"], "chapter_number": 1,
        "status": "PUBLISH_PENDING", "content": "正文"})
    t1 = await maybe_auto_continue(db, p["id"], 1)
    t2 = await maybe_auto_continue(db, p["id"], 1)
    assert t1 and t2 and t1["_id"] == t2["_id"]
    assert await db.col("agent_tasks").count_documents(
        {"project_id": p["id"], "idempotency_key": "auto-write:2"}) == 1
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj["auto_continue_count"] == 1, "重复触发不得重复计数"
    # 关闭时不排
    data(await client.put(base + f"/projects/{p['id']}", json={"auto_continue": False}))
    assert await maybe_auto_continue(db, p["id"], 2) is None


@pytest.mark.anyio
async def test_auto_continue_stops_on_failure_quarantine_cost_target(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "自动续写停止", target_chapters=2, cost_limit=0.0)
    data(await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 5}))
    # Qin 定版全程自动：上一章隔离/失败不停链，照常排下一章
    await db.col("chapters").insert_one({
        "_id": "chap_auto_q", "project_id": p["id"], "chapter_number": 1,
        "status": "QUARANTINED", "content": "正文"})
    _t = await maybe_auto_continue(db, p["id"], 1)
    assert _t and _t["payload"]["chapter_number"] == 2
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj["auto_continue"] is True
    # 失败停止（stop_auto_continue 直接路径，worker 失败路径共用）
    data(await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 5}))
    assert await stop_auto_continue(db, p["id"], "第1章生产失败，自动续写停止，需人工处理")
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj["auto_continue"] is False
    # 达目标章数停
    data(await client.put(base + f"/projects/{p['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 5}))
    await db.col("chapters").update_one({"_id": "chap_auto_q"},
                                        {"$set": {"status": "PUBLISH_PENDING", "chapter_number": 2}})
    assert await maybe_auto_continue(db, p["id"], 2) is None
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert proj["auto_continue"] is False and "目标章数" in proj["auto_continue_stop_reason"]
    # 费用达上限停
    p2 = await create_project(api, "自动续写费用", target_chapters=10, cost_limit=0.001)
    data(await client.put(base + f"/projects/{p2['id']}", json={
        "auto_continue": True, "auto_continue_max_chapters": 5}))
    await db.col("chapters").insert_one({
        "_id": "chap_auto_c", "project_id": p2["id"], "chapter_number": 1,
        "status": "ARCHIVED", "content": "正文"})
    await db.col("model_usage").insert_one({
        "_id": "call_auto_cost", "project_id": p2["id"], "success": True,
        "cost": 0.01, "prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20})
    assert await maybe_auto_continue(db, p2["id"], 1) is None
    proj = await db.col("projects").find_one({"_id": p2["id"]})
    assert proj["auto_continue"] is False and "费用" in proj["auto_continue_stop_reason"]


# ---------- 5. 失败 usage 估算 ----------
@pytest.mark.anyio
async def test_failed_call_estimated_usage(api):
    db = api["db"]
    STATE.fail_models = {"mock-primary": 500, "mock-backup": 500}
    prompt = "这是一个用于估算的提示词。" * 10
    with pytest.raises(Exception):
        await call_llm(db, task_type="chapter_draft", agent="writer",
                       messages=[{"role": "user", "content": prompt}])
    usage = [u async for u in db.col("model_usage").find({}).sort("created_at", 1)]
    assert usage and all(u["success"] is False for u in usage)
    assert all(u["estimated"] is True for u in usage)
    assert all(u["prompt_tokens"] == len(prompt) for u in usage)
    assert all(u["completion_tokens"] == 0 for u in usage)
    assert all(u["cost"] > 0 for u in usage)


@pytest.mark.anyio
async def test_empty_content_keeps_real_usage(api):
    db = api["db"]
    STATE.empty_models = {"mock-primary", "mock-backup"}
    with pytest.raises(Exception):
        await call_llm(db, task_type="chapter_draft", agent="writer",
                       messages=[{"role": "user", "content": "写正文"}])
    usage = [u async for u in db.col("model_usage").find({})]
    assert usage and all(u["success"] is False for u in usage)
    # 空内容响应带真实 usage：记真实值，estimated=false
    assert all(u["estimated"] is False for u in usage)
    assert all(u["prompt_tokens"] == 123 and u["completion_tokens"] == 456 for u in usage)


# ---------- 补充：正文首句残缺 ----------
FRAGMENT = '班了。"林知遥站起身，拍了拍屁股上的灰，"这破地方，多待一刻都是工伤。"'


def test_parse_does_not_eat_opening():
    # 原文构造：解析不得吞字（无标题行时首行完整保留）
    title, content = parse_plain_chapter(FRAGMENT + "\n\n后续正文段落。", "第1章")
    assert content.startswith(FRAGMENT)
    # 带标题行时只剥标题行，正文首句完整
    title, content = parse_plain_chapter(
        "标题：下班\n\n下班了。\n\n林知遥站起身，拍了拍屁股上的灰。", "第1章")
    assert title == "下班" and content.startswith("下班了。")
    # 短开篇不被猜为标题吞掉
    title, content = parse_plain_chapter("雨停了。\n\n正文开始。", "第1章")
    assert title == "第1章" and content.startswith("雨停了。")
    # 续写去重不触碰正文开头、整段重复不删空
    opening = "下班了。林知遥站起身，拍了拍屁股上的灰，往门口走去。"
    assert _strip_overlap(opening, opening) == opening
    assert _strip_overlap("已有正文结尾。" + "甲" * 30, "甲" * 30 + "续写新内容。") == "续写新内容。"


def test_opening_fragment_detected():
    issues = check_opening_completeness(FRAGMENT + "\n\n后续段落，内容完整，标点齐全。")
    assert any(i["type"] == "内容完整性" and i["severity"] in ("major", "minor")
               for i in issues)
    # 进确定性检查汇总（quality_heuristics）
    heur = quality_heuristics(FRAGMENT + "\n\n" + "完整段落。" * 500,
                              word_count_min=100, word_count_max=0)
    assert any(i["type"] == "内容完整性" for i in heur["issues"])
    # 闭合标点开头
    issues = check_opening_completeness("。”林知遥站起身，拍了拍屁股上的灰，往门口走。")
    assert any(i["severity"] == "major" for i in issues)


def test_normal_short_opening_not_flagged():
    # 正常短开篇独立成段不误报
    text = "下班了。\n\n林知遥站起身，拍了拍屁股上的灰，“这破地方，多待一刻都是工伤。”\n\n他往门口走去。"
    assert check_opening_completeness(text) == []
    # 正常对话开篇不误报
    text = "“下班了。”林知遥站起身，拍了拍屁股上的灰。\n\n他往门口走去，夜色正浓。"
    assert check_opening_completeness(text) == []
    # 正常叙述开篇不误报
    text = "林知遥站起身，拍了拍屁股上的灰。\n\n“这破地方，多待一刻都是工伤。”他嘟囔着往门口走。"
    assert check_opening_completeness(text) == []
