"""去模板化润色 P0/P1 回归：整批预算透传/停批、落库 fencing+CAS、
任务唯一索引+入队复用、resume 租约 CAS、opening3 白名单、复审
gather 孤儿取消、选优 targeted 范围、证据计数过滤、cost_cap NaN。
"""
import asyncio
import math
from datetime import timedelta

import pytest

from app import agents, detemplate
from app.llm import BudgetExceeded, CallLimitExceeded, call_json
from app.production import LeaseLost, enqueue_task, validate_task_payload
from app.utils import now

pytestmark = pytest.mark.anyio

CLICHE = ("清晨，他不禁心中一震，嘴角微微上扬，眼中闪过一丝精光。"
          "就在这时，她缓缓开口，淡淡地说道：“账目不对。”"
          "他深吸一口气，不由得点了点头。与此同时，空气仿佛凝固，"
          "全场寂静，鸦雀无声。话音刚落，众人心中一惊，瞳孔一缩。") * 26
CLEAN = ("账房里算盘声停了。她把欠条拍在桌上：“三天，少一文都不行。”"
         "老周缩着脖子应声。窗外雨声渐密，她盯着门槛边的湿脚印，"
         "昨晚明明没下雨。这事没完，她把账本锁进柜子，转身去查后院。") * 32


async def _seed(api, n=3, pid="proj_p0p1"):
    db = api["db"]
    await db.col("projects").insert_one(
        {"_id": pid, "name": "回归测试书", "genre": "玄幻",
         "description": "x" * 30, "status": "active"})
    for i in range(1, n + 1):
        await db.col("chapters").insert_one(
            {"_id": f"{pid}_c{i}", "project_id": pid, "chapter_number": i,
             "title": f"第{i}章 查账", "content": CLICHE,
             "status": "ARCHIVED", "version_count": 1})
        await db.col("chapter_versions").insert_one(
            {"_id": f"ver_{pid}_c{i}_1", "chapter_id": f"{pid}_c{i}",
             "project_id": pid, "chapter_number": i, "version_number": 1,
             "title": f"第{i}章 查账", "content": CLICHE, "source": "draft"})
    return pid


# ---------- P0-1 整批预算 ----------

def test_call_budget_formula_at_least_8_per_chapter_round():
    for n, rounds in ((1, 1), (10, 1), (10, 2), (83, 2), (83, 3)):
        budget = detemplate.detemplate_call_budget(n, rounds)
        assert budget >= 8 * n * rounds, (n, rounds, budget)
    assert detemplate.CALLS_PER_CHAPTER_ROUND >= 8


async def test_call_json_passes_call_limit_override(api):
    """默认单任务上限 1 次时，call_json 带整批预算 override 不被截断。"""
    db = api["db"]
    pid = await _seed(api, 1)
    await db.set_setting("max_llm_calls_per_task", 1)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    for _ in range(3):  # 超过默认上限 1，靠 override 整批预算放行
        res = await call_json(
            db, task_type="quality_review", agent="quality_reviewer",
            system="【任务:quality_review】只输出 JSON",
            user="第1章正文", project_id=pid, task_id=task["_id"],
            call_limit_override=detemplate.detemplate_call_budget(10, 1))
        assert res["parsed"]["scores"]
    # 不带 override 则受默认上限约束
    with pytest.raises(CallLimitExceeded):
        await call_json(
            db, task_type="quality_review", agent="quality_reviewer",
            system="【任务:quality_review】只输出 JSON",
            user="第1章正文", project_id=pid, task_id=task["_id"])


async def test_three_review_agents_pass_override(api, monkeypatch):
    seen = []

    async def fake_call_json(db_, **kw):
        seen.append(kw.get("call_limit_override"))
        if kw["task_type"] == "quality_review":
            parsed = {"scores": {k: 90 for k, _ in agents.QUALITY_DIMS},
                      "issues": [], "summary": "ok"}
        elif kw["task_type"] == "originality_review":
            parsed = {"risk_level": "低", "similarities": [],
                      "issues": [], "summary": "ok"}
        else:
            parsed = {"passed": True, "risk_level": "无",
                      "violations": [], "summary": "ok"}
        return {"parsed": parsed, "content": "{}", "model_name": "mock"}

    monkeypatch.setattr(agents, "call_json", fake_call_json)
    ctx = {"project_id": "p", "chapter_number": 1, "bible": {},
           "characters": [], "chapter_plan": {}}
    budget = detemplate.detemplate_call_budget(12, 2)
    await agents.quality_review_agent(
        api["db"], ctx, "正文", "标题", task_id="t", round_no=1,
        version_number=1, call_limit_override=budget)
    await agents.originality_review_agent(
        api["db"], ctx, "正文", task_id="t", round_no=1, version_number=1,
        compare_docs=[], call_limit_override=budget)
    await agents.compliance_review_agent(
        api["db"], ctx, "正文", task_id="t", round_no=1, version_number=1,
        call_limit_override=budget)
    assert seen == [budget, budget, budget]


async def test_semantic_review_reraises_budget(api, monkeypatch):
    async def boom(db_, **kw):
        assert kw.get("call_limit_override") == 999
        raise BudgetExceeded("费用上限")

    monkeypatch.setattr(detemplate, "call_json", boom)
    with pytest.raises(BudgetExceeded):
        await detemplate._diagnosis_semantic_review(
            api["db"], project_id="p", task_id="t",
            diagnosis=[{"category": "套话堆叠", "evidence": "心中一震"}],
            before_text="心中一震", after_text="她停下脚步",
            call_limit_override=999)


async def test_budget_exception_stops_batch_not_swallowed(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, 3)
    await db.set_setting("worker_concurrency", 1)
    calls = []

    async def fake_agent(db_, **kw):
        calls.append(kw["chapter"]["chapter_number"])
        raise BudgetExceeded("全局费用上限已达")

    monkeypatch.setattr(detemplate, "detemplate_agent", fake_agent)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    with pytest.raises(BudgetExceeded):
        await detemplate.run_detemplate(db, task)
    assert calls == [1]  # 停批：不再逐章尝试、不进重试轮
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    cp = fresh["checkpoint"]
    assert not (cp.get("done") or {}).get("1")  # 预算章不标 done，可续跑
    assert cp["results"][0]["budget_exceeded"] is True


async def test_review_budget_exception_stops_batch(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, 2)
    await db.set_setting("worker_concurrency", 1)

    async def fake_agent(db_, **kw):
        return {"content": CLEAN, "title": "t", "model_attribution": None}

    async def fake_review(db_, **kw):
        assert kw.get("call_limit_override") == \
            detemplate.detemplate_call_budget(2, 1)
        raise CallLimitExceeded("单任务模型调用已达上限")

    monkeypatch.setattr(detemplate, "detemplate_agent", fake_agent)
    monkeypatch.setattr(detemplate, "_independent_review", fake_review)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    with pytest.raises(CallLimitExceeded):
        await detemplate.run_detemplate(db, task)
    ch = await db.col("chapters").find_one({"_id": f"{pid}_c1"})
    assert ch["content"] == CLICHE  # 未误判保留原稿完成，未覆盖


async def test_default_60_limit_runs_at_least_10_chapters(api):
    """默认单任务上限 60 次：12 章整批（每章 8 次调用）必须跑完。"""
    db = api["db"]
    pid = await _seed(api, 12)
    await db.set_setting("max_llm_calls_per_task", 60)
    await db.set_setting("worker_concurrency", 6)
    est = await detemplate.estimate_detemplate(db, pid, "all", 1)
    assert est["estimated_calls"] >= 8 * 12
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 12, result
    usage = await db.col("model_usage").count_documents(
        {"task_id": task["_id"]})
    assert usage > 60  # 整批预算覆盖复审，确实突破了默认 60 上限


# ---------- P0-2 落库 fencing + CAS ----------

async def test_polish_write_cas_keeps_concurrent_edit(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, 1)
    edits = {"n": 0}

    async def fake_agent(db_, **kw):
        edits["n"] += 1
        # 润色期间章节被并发修改（正文+版本都变）
        await db_.col("chapters").update_one(
            {"_id": f"{pid}_c1"},
            {"$set": {"content": CLICHE + f"并发编辑{edits['n']}",
                      "version_count": 1 + edits["n"]}})
        return {"content": CLEAN, "title": "t", "model_attribution": None}

    monkeypatch.setattr(detemplate, "detemplate_agent", fake_agent)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    result = await detemplate.run_detemplate(db, task)
    assert result["polished_count"] == 0
    ch = await db.col("chapters").find_one({"_id": f"{pid}_c1"})
    assert ch["content"].startswith(CLICHE)  # 最新稿未被润色稿覆盖
    assert "并发编辑" in ch["content"]


async def test_polish_write_fencing_lease_lost(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, 1)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]},
        {"$set": {"status": "RUNNING", "locked_by": "w1",
                  "execution_token": "tok1",
                  "lease_expires_at": now() + timedelta(seconds=600)}})

    async def fake_agent(db_, **kw):
        # 执行期间租约被转移给新执行体
        await db_.col("agent_tasks").update_one(
            {"_id": task["_id"]},
            {"$set": {"locked_by": "w2", "execution_token": "tok2"}})
        return {"content": CLEAN, "title": "t", "model_attribution": None}

    monkeypatch.setattr(detemplate, "detemplate_agent", fake_agent)
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    with pytest.raises(LeaseLost):
        await detemplate.run_detemplate(
            db, fresh, worker_id="w1", execution_token="tok1")
    ch = await db.col("chapters").find_one({"_id": f"{pid}_c1"})
    assert ch["content"] == CLICHE and ch["version_count"] == 1
    vers = await db.col("chapter_versions").count_documents(
        {"chapter_id": f"{pid}_c1", "source": "detemplate_polish"})
    assert vers == 0  # 旧执行体未落任何润色版本


# ---------- P0-3 唯一索引 + 入队复用 + resume 租约 CAS ----------

async def test_detemplate_unique_index_and_enqueue_reuse(api):
    db = api["db"]
    pid = await _seed(api, 1)
    cursor = await db.col("agent_tasks").list_indexes()
    indexes = [ix async for ix in cursor]
    assert any(ix["name"] == "uq_task_active_detemplate" and ix.get("unique")
               for ix in indexes)
    payload = {"scope": "all", "max_rounds": 1, "cost_cap": 0}
    first, created = await enqueue_task(
        db, pid, "detemplate_polish", payload, agent="writer")
    assert created
    second, created2 = await enqueue_task(
        db, pid, "detemplate_polish", payload, agent="writer")
    assert not created2 and second["_id"] == first["_id"]
    # 并发入队只留一个活跃任务
    results = await asyncio.gather(*[
        enqueue_task(db, pid, "detemplate_polish", payload, agent="writer")
        for _ in range(5)])
    assert {t["_id"] for t, _ in results} == {first["_id"]}
    active = await db.col("agent_tasks").count_documents(
        {"project_id": pid, "task_type": "detemplate_polish",
         "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
    assert active == 1


async def test_resume_cas_lease_snapshot(api, monkeypatch):
    db = api["db"]
    pid = await _seed(api, 1)
    task = await detemplate.start_detemplate(db, pid, "all", 1, 0)
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]},
        {"$set": {"status": "RUNNING", "paused": True, "locked_by": "w1",
                  "execution_token": "tok1",
                  "lease_expires_at": now() + timedelta(seconds=600)}})
    real_estimate = detemplate.estimate_detemplate

    async def estimate_then_steal_lease(db_, *a, **kw):
        est = await real_estimate(db_, *a, **kw)
        # resume 读到旧租约后、写回前，任务被新执行体领取
        await db_.col("agent_tasks").update_one(
            {"_id": task["_id"]},
            {"$set": {"locked_by": "w2", "execution_token": "tok2",
                      "lease_expires_at": now() + timedelta(seconds=900)}})
        return est

    monkeypatch.setattr(detemplate, "estimate_detemplate",
                        estimate_then_steal_lease)
    resumed = await detemplate.resume_detemplate(db, pid, "all", 1, 0)
    # CAS 快照不符：不得清新执行体的锁、不得解暂停、返回最新状态
    assert resumed["locked_by"] == "w2"
    assert resumed["execution_token"] == "tok2"
    assert resumed["paused"] is True


# ---------- P1 ----------

async def test_opening3_whitelist(api):
    out = validate_task_payload(
        "detemplate_polish", {"scope": "opening3", "max_rounds": 2,
                              "cost_cap": 0})
    assert out["scope"] == "opening3"
    db = api["db"]
    pid = await _seed(api, 3)
    task = await detemplate.start_detemplate(db, pid, "opening3", 1, 0)
    assert task["payload"]["scope"] == "opening3"
    assert len(task["payload"]["chapter_ids"]) == 3


async def test_review_gather_cancels_orphans(api, monkeypatch):
    state = {"cancelled": 0, "completed": 0}

    async def boom(db_, *a, **kw):
        raise BudgetExceeded("费用上限")

    async def slow(db_, *a, **kw):
        try:
            await asyncio.sleep(30)
            state["completed"] += 1
            return {}
        except asyncio.CancelledError:
            state["cancelled"] += 1
            raise

    monkeypatch.setattr(detemplate, "quality_review_agent", boom)
    monkeypatch.setattr(detemplate, "originality_review_agent", slow)
    monkeypatch.setattr(detemplate, "compliance_review_agent", slow)
    with pytest.raises(BudgetExceeded):
        await asyncio.wait_for(detemplate._independent_review(
            api["db"], project_id="p", project_name="书",
            chapter={"chapter_number": 1}, text="正文", title="t",
            task_id="t", round_no=1, version_number=1, compare_docs=[]),
            timeout=5)
    assert state == {"cancelled": 2, "completed": 0}


def _review(total=90, resolved=None):
    return {"quality_total": total, "originality_risk": "低",
            "compliance_passed": True, "critical_count": 0,
            "major_count": 0, "issues": [],
            "resolved_diagnoses": resolved or []}


def test_choose_better_targeted_only_cliche_and_summary():
    before_text = "清晨他推开账房的门，心中一震，嘴角微微上扬。"
    after_text = "清晨他推开账房的门。她把欠条拍在桌上，老周缩着脖子。"
    # AI味证据是章首样本句，保留首句不等于未针对
    diag = [{"category": "AI味风险高", "severity": "major",
             "evidence": "清晨他推开账房的门"}]
    resolved = [{"category": "AI味风险高",
                 "status": "semantically_resolved",
                 "before_evidence": "清晨他推开账房的门",
                 "after_evidence": "她把欠条拍在桌上",
                 "reasoning": "套话已删改成具体动作", "confidence": 0.9}]
    decision = detemplate.choose_better(
        _review(80), _review(90, resolved), 60, 10,
        diagnosis=diag, before_text=before_text, after_text=after_text)
    assert decision["accept"], decision["reasons"]
    # 套话证据句原样保留 = 未针对，必须拒绝
    diag2 = [{"category": "套话堆叠", "severity": "major",
              "evidence": "心中一震，嘴角微微上扬"}]
    resolved2 = [dict(resolved[0], category="套话堆叠",
                      before_evidence="心中一震，嘴角微微上扬")]
    decision2 = detemplate.choose_better(
        _review(80), _review(90, resolved2), 60, 10,
        diagnosis=diag2, before_text=before_text,
        after_text="清晨他推开账房的门，心中一震，嘴角微微上扬。她走了。")
    assert not decision2["accept"]
    assert any("未针对" in r for r in decision2["reasons"])


def test_review_summary_counts_filter_unverified_evidence():
    q = {"scores": {}, "llm_total": 90, "summary": "",
         "issues": [
             {"type": "剧情逻辑", "severity": "critical",
              "evidence": "编造的证据", "evidence_verified": False},
             {"type": "语言质量", "severity": "major",
              "evidence": "原文句子", "evidence_verified": True},
             {"type": "语言质量", "severity": "major",
              "evidence": "未标注证据"}]}
    o = {"risk_level": "低", "summary": "", "issues": []}
    c = {"passed": False, "risk_level": "低", "summary": "",
         "violations": [{"type": "其他", "severity": "major",
                         "evidence": "编造违规",
                         "evidence_verified": False}]}
    summary = detemplate._review_summary(q, o, c)
    assert summary["critical_count"] == 0  # 验真失败不计数
    assert summary["major_count"] == 2     # 验真通过 + 未标注
    assert summary["compliance_passed"] is True  # 仅未验真违规不误杀
    assert len(summary["issues"]) == 4     # 条目保留留痕


async def test_cost_cap_nan_rejected(api):
    for bad in (math.nan, math.inf, -math.inf, -1):
        with pytest.raises(ValueError):
            validate_task_payload(
                "detemplate_polish",
                {"scope": "all", "max_rounds": 1, "cost_cap": bad})
        with pytest.raises(ValueError):
            detemplate._validate_cost_cap(bad)
    db = api["db"]
    pid = await _seed(api, 1)
    with pytest.raises(ValueError):
        await detemplate.start_detemplate(db, pid, "all", 1, math.nan)
    with pytest.raises(ValueError):
        await detemplate.resume_detemplate(db, pid, "all", 1, math.inf)
    assert detemplate._validate_cost_cap(0) == 0
    assert detemplate._validate_cost_cap(12.5) == 12.5
