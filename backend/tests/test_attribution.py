"""模型归属回归：版本/审查落库、主备标记、存量推导、正文隔离、汇总。"""
from __future__ import annotations

import pytest

from app.attribution import (attribution_from_result, derive_attribution,
                             merge_attributions, unknown_attribution)
from app.llm import call_llm
from app.short_story import build_submission_package
from app.utils import format_publish_text, new_id, now
from helpers import chapter_by_number, data, planned_project, produce_and_wait
from mock_llm import STATE

pytestmark = pytest.mark.anyio


def _res(model="mock-primary", **kw):
    base = {"model_name": model, "model_display_name": "测试模型",
            "provider_type": "openai_compatible", "model_config_id": "m1",
            "call_id": new_id("call_"), "usage": {"prompt_tokens": 10,
                                                  "completion_tokens": 20},
            "cost": 0.01, "latency_ms": 100, "attempts": 1}
    base.update(kw)
    return base


def test_merge_and_unknown_attribution():
    a = attribution_from_result(_res(), agent="writer",
                                task_type="chapter_draft")
    b = attribution_from_result(
        _res("mock-backup", is_fallback=True,
             fallback_from_name="mock-primary"),
        agent="writer", task_type="chapter_draft")
    merged = merge_attributions([a, b], agent="writer",
                                task_type="chapter_draft")
    assert merged["model_names"] == ["mock-primary", "mock-backup"]
    assert merged["fallback_used"] is True
    assert merged["fallback_from_name"] == "mock-primary"
    assert merged["total_tokens"] == 60
    assert merged["recorded"] is True
    unknown = unknown_attribution(agent="writer")
    assert unknown["recorded"] is False
    assert unknown["model_name"] is None


async def test_legacy_derive_and_unrecorded(db):
    await db.col("model_usage").insert_one({
        "_id": "call_legacy", "call_id": "call_legacy", "project_id": "p1",
        "task_id": "task_legacy", "agent": "writer",
        "task_type": "chapter_draft", "model_config_id": "m1",
        "model_name": "legacy-model", "model_display_name": "旧模型",
        "provider_type": "openai_compatible", "success": True,
        "prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12,
        "cost": 0.001, "latency_ms": 50, "attempt": 1, "created_at": now()})
    got = await derive_attribution(db, agent="writer",
                                   task_type="chapter_draft",
                                   task_id="task_legacy", project_id="p1")
    assert got["model_name"] == "legacy-model"
    assert got["derived"] is True
    missing = await derive_attribution(db, agent="writer",
                                       task_type="chapter_draft",
                                       task_id="nope", project_id="nope")
    assert missing["recorded"] is False


async def test_fallback_attribution_marked(db):
    STATE.fail_models = {"mock-primary": 500}
    try:
        res = await call_llm(
            db, task_type="chapter_draft", agent="writer",
            messages=[{"role": "system", "content": "【任务:chapter_draft】"},
                      {"role": "user", "content": "写一章"}],
            project_id="p_fallback", task_id="task_fallback")
    finally:
        STATE.fail_models = {}
    attr = attribution_from_result(res, agent="writer",
                                   task_type="chapter_draft")
    assert attr["model_name"] == "mock-backup"
    assert attr["fallback_used"] is True
    assert attr["fallback_from_name"] == "mock-primary"
    usage = await db.col("model_usage").find_one(
        {"call_id": res["call_id"]})
    assert usage["is_fallback"] is True
    assert usage["fallback_from_name"] == "mock-primary"


async def test_chapter_versions_reviews_attribution_and_isolation(api):
    p = await planned_project(api, "归属测试书")
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await chapter_by_number(api, p["id"], 1)
    assert ch["versions"], "应有版本"
    for v in ch["versions"]:
        attr = v["model_attribution"]
        assert attr["recorded"] is True, v
        assert attr["model_name"] in ("mock-primary", "mock-backup")
    for leg in ("reviews", "originality_checks", "compliance_checks"):
        assert ch[leg], leg
        for r in ch[leg]:
            assert r["model_attribution"]["recorded"] is True, (leg, r)
    # 正文隔离：复制文本不含模型名/归属标记
    assert "mock-primary" not in ch["publish_text"]
    assert "mock-backup" not in ch["publish_text"]
    assert "model_attribution" not in ch["publish_text"]
    assert "mock-" not in (ch.get("content") or "")
    # 项目模型构成汇总
    client, base = api["client"], api["api"]
    overview = data(await client.get(base + f"/projects/{p['id']}/overview"))
    assert overview["model_composition"]
    assert overview["model_composition"][0]["calls"] >= 1
    assert "failure_rate" in overview["model_composition"][0]
    # 模型管理：配置 vs 实际
    models = data(await client.get(base + "/models"))
    primary = next(m for m in models["items"]
                   if m["model_name"] == "mock-primary")
    assert primary["actual_usage"]["calls"] >= 1
    assert "last_called_at" in primary["actual_usage"]
    assert "configured_for" in primary
    # 成本页按模型汇总含失败率/平均耗时
    costs = data(await client.get(base + "/costs/summary",
                                  params={"days": 0}))
    assert costs["by_model"]
    assert "failure_rate" in costs["by_model"][0]
    assert "avg_latency_ms" in costs["by_model"][0]


def test_submission_package_copy_text_isolation():
    story = {"_id": "story_x", "title": "测试短篇", "genre": "脑洞",
             "target_tier": "ultra_short", "target_words": 12000,
             "status": "ready", "synopsis": "简介", "tags": ["脑洞"],
             "outline_attribution": attribution_from_result(
                 _res(), agent="plot_planner", task_type="plot_plan")}
    body = "她推开门，看见桌上放着一封信。\n\n信上只有一句话。"
    pkg = build_submission_package(story, body)
    assert pkg["meta_attribution"]["model_name"] == "mock-primary"
    assert "mock-primary" not in pkg["copy_text"]
    assert "model_attribution" not in pkg["copy_text"]
    text = format_publish_text("标题", body, 1)
    assert "mock-" not in text


def test_frontend_model_badge_static():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "frontend" / "src"
    badge = root / "components" / "ModelBadge.vue"
    assert badge.exists(), "应有 ModelBadge 组件"
    text = badge.read_text(encoding="utf-8")
    assert "模型未记录" in text
    assert "备用" in text
    # 复制正文逻辑不得拼入徽标/模型名
    for name in ("Chapters.vue", "ShortStories.vue", "Publishing.vue"):
        src = (root / "views" / name).read_text(encoding="utf-8")
        assert "ModelBadge" in src, name
