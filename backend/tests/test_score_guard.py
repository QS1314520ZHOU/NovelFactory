"""分数趋势守卫：连降触发/噪声不触发/均分/维度/诊断证据/策略观察/幂等/
短故事不触发/开关/备用模型默认关与开启/生产管线注入。"""
from __future__ import annotations

import pytest

from app.context import context_as_prompt
from app.production import select_best_candidate
from app.score_guard import (detect_triggers, evaluate_score_guard, guard_settings,
                             prepare_score_guard_for_chapter, score_guard_overview)
from app.utils import new_id, now, shingle_hashes
from helpers import create_project, data, planned_project, produce_and_wait
from mock_llm import STATE

DIMS = ["plot_advance", "character", "language", "scene_detail",
        "readability", "coherence"]


def scores(total, **over):
    out = {k: total for k in DIMS}
    out.update(over)
    return out


async def seed_chapters(db, project_id, totals, *, dim_overrides=None,
                        contents=None, rounds=None):
    """按 totals 造归档章节 + 最终审查；rounds={章号:[(total,scores),...]}。"""
    dim_overrides = dim_overrides or {}
    contents = contents or {}
    rounds = rounds or {}
    for i, total in enumerate(totals, start=1):
        sc = scores(total, **dim_overrides.get(i, {}))
        content = contents.get(i) or (
            f"第{i}章的独特开场，人物在地点{i}处理事件{i}。\n\n"
            + "\n\n".join(f"这是第{i}章第{j}段，推进线索{i}-{j}，人物做出选择{j}。"
                          for j in range(1, 12)))
        await db.col("chapters").insert_one({
            "_id": new_id("chap_"), "project_id": project_id, "chapter_number": i,
            "title": f"第{i}章", "content": content, "status": "PUBLISH_PENDING",
            "word_count": 2500, "shingle_hashes": shingle_hashes(content),
            "stats": {"total_score": total, "scores": sc,
                      "rework_count": max(0, len(rounds.get(i, [])) - 1)},
            "created_at": now(), "updated_at": now()})
        chapter_rounds = rounds.get(i) or [(total, sc)]
        for r_no, (r_total, r_scores) in enumerate(chapter_rounds, start=1):
            await db.col("reviews").insert_one({
                "_id": new_id("rev_"), "project_id": project_id,
                "chapter_number": i, "round": r_no, "version_number": r_no,
                "source": "llm+deterministic", "total": r_total,
                "scores": r_scores, "passed": r_total >= 85, "issues": [],
                "created_at": now()})


async def make_project(api, name, totals, **kw):
    p = await create_project(api, name, genre="悬疑")
    await seed_chapters(api["db"], p["id"], totals, **kw)
    return p


@pytest.mark.anyio
async def test_consecutive_decline_triggers_with_diagnosis(api):
    p = await make_project(api, "守卫连降", [92, 90, 88])
    res = await evaluate_score_guard(api["db"], p["id"])
    assert res["action"] == "triggered"
    event = res["event"]
    assert event["status"] == "observing" and event["trigger_chapter"] == 3
    assert any(t["type"] == "consecutive_decline" for t in event["triggers"])
    assert event["diagnosis"]["conclusion"]
    assert {c["code"] for c in event["diagnosis"]["causes"]} == {
        "repeat_plot", "memory_pollution", "foreshadow_backlog",
        "weak_plan", "rework_overfit", "review_drift"}
    assert event["strategy"]["actions"]
    assert "分数趋势守卫" in event["strategy"]["directive"]


@pytest.mark.anyio
async def test_single_chapter_noise_does_not_trigger(api):
    # 跌一章就回升 / 只跌两章，都不触发
    for name, totals in [("守卫噪声一", [90, 91, 84, 90]),
                         ("守卫噪声二", [90, 89, 88, 89]),
                         ("守卫噪声三", [90, 88])]:
        p = await make_project(api, name, totals)
        res = await evaluate_score_guard(api["db"], p["id"])
        assert res["action"] == "normal", (name, res)
        assert await api["db"].col("score_guard_events").count_documents(
            {"project_id": p["id"]}) == 0


@pytest.mark.anyio
async def test_mean_drop_triggers_without_consecutive_decline(api):
    # 此前5章均分92，近5章均分88.8，降3.2；近章上下波动非连降
    p = await make_project(api, "守卫均分", [92, 92, 92, 92, 92,
                                             88, 90, 88, 90, 88])
    res = await evaluate_score_guard(api["db"], p["id"])
    assert res["action"] == "triggered"
    types = {t["type"] for t in res["event"]["triggers"]}
    assert "mean_drop" in types and "consecutive_decline" not in types
    ev = next(t for t in res["event"]["triggers"] if t["type"] == "mean_drop")
    assert ev["evidence"]["drop"] >= 3


@pytest.mark.anyio
async def test_key_dimension_decline_triggers(api):
    # 总分稳定，阅读吸引力连降3章
    p = await make_project(
        api, "守卫维度", [90, 90, 90],
        dim_overrides={1: {"readability": 95}, 2: {"readability": 90},
                       3: {"readability": 85}})
    res = await evaluate_score_guard(api["db"], p["id"])
    assert res["action"] == "triggered"
    dim = [t for t in res["event"]["triggers"] if t["type"] == "dimension_decline"]
    assert dim and dim[0]["dimension"] == "readability"
    assert "阅读吸引力" in dim[0]["label"]


@pytest.mark.anyio
async def test_diagnosis_evidence_numbers(api):
    db = api["db"]
    p = await create_project(api, "守卫诊断证据", genre="悬疑")
    same = "苏晚推开旧书铺的门，看见桌上放着青铜钥匙和名单残页。\n\n" + "\n\n".join(
        f"她沿着河堤走到石桥边，第{j}次核对名单上的名字，心里越来越不安。"
        for j in range(10))
    await seed_chapters(
        db, p["id"], [93, 90, 87],
        contents={1: same, 2: same, 3: same},
        rounds={3: [(95, scores(95, readability=96)),
                    (87, scores(87, readability=84))]})
    # 伏笔超期 + 事实堆积 + 弱计划
    for i in range(3):
        await db.col("foreshadows").insert_one({
            "_id": new_id("fs_"), "project_id": p["id"], "title": f"超期伏笔{i}",
            "status": "planted", "planted_chapter": 1,
            "planned_payoff_chapter": 2, "created_at": now(), "updated_at": now()})
    await db.col("story_bibles").insert_one({
        "_id": new_id("bible_"), "project_id": p["id"],
        "facts": [f"事实{i}" for i in range(150)],
        "unresolved_conflicts": [f"冲突{i}" for i in range(12)],
        "created_at": now(), "updated_at": now()})
    await db.col("chapter_plans").insert_one({
        "_id": new_id("plan_"), "project_id": p["id"], "chapter_number": 4,
        "title": "过渡", "goal": "过渡", "summary": "走路",
        "scenes": [{"conflict": ""}], "key_events": [], "ending_hook": "",
        "created_at": now(), "updated_at": now()})
    res = await evaluate_score_guard(db, p["id"])
    causes = {c["code"]: c for c in res["event"]["diagnosis"]["causes"]}
    assert causes["repeat_plot"]["evidence"]["max_similarity"] >= 0.9
    assert causes["repeat_plot"]["level"] == "主要可能"
    assert causes["foreshadow_backlog"]["evidence"]["overdue"] == 3
    assert causes["memory_pollution"]["evidence"]["bible_facts"] == 150
    assert causes["weak_plan"]["evidence"]["weak_plans"] >= 1
    assert causes["weak_plan"]["evidence"]["missing_ending_hook"] >= 1
    assert causes["rework_overfit"]["evidence"]["avg_readability_delta"] == -12
    assert causes["review_drift"]["evidence"]["max_std"] >= 3
    for c in causes.values():
        assert c["conclusion"] and c["evidence"]


@pytest.mark.anyio
async def test_strategy_applied_logged_and_observation_resolves(api):
    db = api["db"]
    p = await make_project(api, "守卫观察解除", [92, 90, 88])
    await db.col("chapter_plans").insert_one({
        "_id": new_id("plan_"), "project_id": p["id"], "chapter_number": 4,
        "title": "反击", "goal": "反击", "summary": "主角反击",
        "scenes": [{"conflict": "正面冲突"}], "key_events": ["反击", "揭晓"],
        "ending_hook": "危机再临", "created_at": now(), "updated_at": now()})
    guard = await prepare_score_guard_for_chapter(db, p["id"], 4, task_id=None)
    assert guard and guard["level"] == 1 and guard["backup_model_id"] is None
    event = await db.col("score_guard_events").find_one({"project_id": p["id"]})
    assert event["strategy"]["applied_chapters"] == [4]
    assert event["strategy"]["applications"][0]["actions"]
    plan = await db.col("chapter_plans").find_one(
        {"project_id": p["id"], "chapter_number": 4})
    assert "分数趋势守卫" in plan["score_guard_notes"]
    # 观察2章回升（均分91 > 触发时均分90）解除
    await seed_chapters(db, p["id"], [])  # no-op 保持夹具语义清晰
    for n, total in [(4, 91), (5, 91)]:
        await db.col("chapters").insert_one({
            "_id": new_id("chap_"), "project_id": p["id"], "chapter_number": n,
            "title": f"第{n}章", "content": f"第{n}章回升内容，冲突升级。",
            "status": "PUBLISH_PENDING", "word_count": 2500,
            "stats": {"total_score": total, "scores": scores(total)},
            "created_at": now(), "updated_at": now()})
        if n == 4:
            await prepare_score_guard_for_chapter(db, p["id"], 5)
    res = await evaluate_score_guard(db, p["id"], upto_chapter=5)
    assert res["action"] == "resolved"
    assert res["event"]["status"] == "resolved"
    assert res["event"]["observation"]["result"] == "resolved"


@pytest.mark.anyio
async def test_observation_no_recovery_escalates_without_stopping(api):
    db = api["db"]
    p = await make_project(api, "守卫升级", [92, 90, 88])
    await prepare_score_guard_for_chapter(db, p["id"], 4)
    for n, total in [(4, 86), (5, 85)]:
        await db.col("chapters").insert_one({
            "_id": new_id("chap_"), "project_id": p["id"], "chapter_number": n,
            "title": f"第{n}章", "content": f"第{n}章仍在下滑。",
            "status": "PUBLISH_PENDING", "word_count": 2500,
            "stats": {"total_score": total, "scores": scores(total)},
            "created_at": now(), "updated_at": now()})
        if n == 4:
            await prepare_score_guard_for_chapter(db, p["id"], 5)
    res = await evaluate_score_guard(db, p["id"], upto_chapter=5)
    assert res["action"] == "escalated"
    assert res["event"]["level"] == 2
    assert res["event"]["status"] == "observing"  # 不停链、不隔离
    assert any(a["code"] == "plan_refresh"
               for a in res["event"]["strategy"]["actions"])
    guard = await prepare_score_guard_for_chapter(db, p["id"], 6)
    assert guard["level"] == 2


@pytest.mark.anyio
async def test_idempotent_trigger_and_application(api):
    db = api["db"]
    p = await make_project(api, "守卫幂等", [92, 90, 88])
    r1 = await evaluate_score_guard(db, p["id"])
    r2 = await evaluate_score_guard(db, p["id"])
    assert r1["event"]["_id"] == r2["event"]["_id"]
    assert await db.col("score_guard_events").count_documents(
        {"project_id": p["id"]}) == 1
    task = {"_id": new_id("task_"), "project_id": p["id"],
            "task_type": "write_chapter", "status": "RUNNING",
            "payload": {"chapter_number": 4}, "created_at": now(),
            "updated_at": now()}
    await db.col("agent_tasks").insert_one(task)
    g1 = await prepare_score_guard_for_chapter(db, p["id"], 4, task_id=task["_id"])
    g2 = await prepare_score_guard_for_chapter(db, p["id"], 4, task_id=task["_id"])
    assert g1["event_id"] == g2["event_id"]
    event = await db.col("score_guard_events").find_one({"project_id": p["id"]})
    assert len(event["strategy"]["applications"]) == 1
    logs = await db.col("task_logs").count_documents(
        {"task_id": task["_id"], "reason": {"$regex": "分数趋势守卫"}})
    assert logs == 1


@pytest.mark.anyio
async def test_short_story_not_applicable(api):
    db = api["db"]
    story_id = new_id("short_")
    await db.col("short_stories").insert_one({
        "_id": story_id, "title": "短篇", "status": "draft",
        "created_at": now(), "updated_at": now()})
    res = await evaluate_score_guard(db, story_id)
    assert res["applicable"] is False and res["action"] == "skipped"
    assert await prepare_score_guard_for_chapter(db, story_id, 2) is None
    assert await db.col("score_guard_events").count_documents({}) == 0


@pytest.mark.anyio
async def test_guard_switch_off_no_trigger(api):
    db = api["db"]
    await db.set_setting("score_guard_enabled", False)
    p = await make_project(api, "守卫关闭", [92, 90, 88])
    res = await evaluate_score_guard(db, p["id"])
    assert res["action"] == "disabled" and res["event"] is None
    assert await prepare_score_guard_for_chapter(db, p["id"], 4) is None
    overview = await score_guard_overview(db, p["id"])
    assert overview["status"] == "disabled"
    assert overview["trend"]["points"]  # 趋势仍可看，只是不触发


@pytest.mark.anyio
async def test_backup_model_default_off_and_opt_in(api):
    db = api["db"]
    p = await make_project(api, "守卫备用默认关", [92, 90, 88])
    guard = await prepare_score_guard_for_chapter(db, p["id"], 4)
    assert guard["backup_model_id"] is None
    event = await db.col("score_guard_events").find_one({"project_id": p["id"]})
    backup_action = next(a for a in event["strategy"]["actions"]
                         if a["code"] == "backup_model")
    assert "未开启" in backup_action["detail"]

    # 开启后：下一章正文改用备用模型，且只用一章
    await db.set_setting("score_guard_switch_backup_model", True)
    p2 = await make_project(api, "守卫备用开启", [92, 90, 88])
    guard2 = await prepare_score_guard_for_chapter(db, p2["id"], 4)
    assert guard2["backup_model_id"] == db.backup_id
    guard3 = await prepare_score_guard_for_chapter(db, p2["id"], 5)
    assert guard3["backup_model_id"] is None  # 只写一章


@pytest.mark.anyio
async def test_score_guard_api_and_settings(api):
    client, base = api["client"], api["api"]
    p = await make_project(api, "守卫接口", [92, 90, 88])
    await evaluate_score_guard(api["db"], p["id"])
    res = data(await client.get(base + f"/projects/{p['id']}/score-guard"))
    assert res["status"] == "observing" and res["status_cn"] == "观察中"
    assert [pt["total"] for pt in res["trend"]["points"]] == [92, 90, 88]
    assert res["trend"]["dimension_trends"]["readability"]["decline_run"] == 3
    assert res["active_event"]["diagnosis"]["conclusion"]
    # 设置可配置且校验范围
    out = data(await client.put(base + "/settings", json={"values": {
        "score_guard_decline_chapters": 4,
        "score_guard_mean_drop_threshold": 4.5,
        "score_guard_switch_backup_model": True}}))
    assert out["score_guard_decline_chapters"] == 4
    bad = await client.put(base + "/settings", json={"values": {
        "score_guard_decline_chapters": 99}})
    assert bad.status_code == 400


def test_context_compression_and_rework_selection():
    ctx = {
        "project_name": "测试", "chapter_number": 10,
        "bible": {"world_background": "背景", "rules": ["规则一"]},
        "characters": [{"name": "主角", "role": "主角", "in_current_plan": True,
                        "condition": "正常", "location": "城里"}],
        "key_facts": [f"关键事实{i}" for i in range(20)],
        "facts": [f"普通事实{i}" for i in range(30)],
        "recent_events": [{"chapter_number": 9, "event": "普通事件"}],
        "chapter_plan": {"title": "反击", "goal": "反击", "summary": "概要",
                         "ending_hook": "钩子"},
        "score_guard": {"level": 1, "directive": "【分数趋势守卫·策略等级1】强化冲突"},
    }
    prod = context_as_prompt(ctx, profile="production")
    assert "分数趋势守卫" in prod and "普通事实" not in prod
    assert "关键事实19" in prod and "关键事实0" not in prod
    full = context_as_prompt(ctx)  # 审查/记忆不受守卫压缩影响
    assert "分数趋势守卫" not in full and "普通事实" in full
    # 返工选优：守卫激活时不选吸引力被磨平的高总分稿
    cands = [
        {"version_number": 1, "total": 90, "critical_count": 0,
         "continuity_major_count": 0, "scores": scores(90, readability=70)},
        {"version_number": 2, "total": 89, "critical_count": 0,
         "continuity_major_count": 0, "scores": scores(89, readability=95)},
    ]
    assert select_best_candidate(cands)["version_number"] == 1
    assert select_best_candidate(cands, guard_aware=True)["version_number"] == 2
    # 纯函数：单章噪声不触发
    cfg = guard_settings({})
    pts = [{"chapter_number": i, "total": t, "scores": scores(t)}
           for i, t in enumerate([90, 84, 90], start=1)]
    assert detect_triggers(pts, cfg) == []


@pytest.mark.anyio
async def test_production_pipeline_applies_guard(api):
    db = api["db"]
    p = await planned_project(api, "守卫生产注入")
    await seed_chapters(db, p["id"], [92, 90, 88])
    STATE.prompts.clear()
    await produce_and_wait(api, p["id"], chapter_number=4)
    event = await db.col("score_guard_events").find_one({"project_id": p["id"]})
    assert event is not None
    assert event["strategy"]["applied_chapters"] == [4]
    draft_prompts = [x for x in STATE.prompts if x["marker"] == "chapter_draft"]
    assert draft_prompts and "分数趋势守卫" in draft_prompts[-1]["user"]
    # 第4章 mock 质量92分，观察1章未满；第5章后回升解除
    await produce_and_wait(api, p["id"], chapter_number=5)
    event = await db.col("score_guard_events").find_one({"project_id": p["id"]})
    assert event["status"] == "resolved", event
