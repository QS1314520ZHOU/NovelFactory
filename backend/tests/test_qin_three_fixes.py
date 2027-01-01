"""Qin三项整改回归：可选建议/费用默认上限并发预留/合规阻断。"""
import asyncio

import pytest

from app import detemplate
from app.llm import (BudgetExceeded, effective_global_cost_limit,
                     model_priced, release_budget, reserve_budget)
from app.production import select_best_candidate
from app.publishing import _compliance_ok
from app.short_story import build_submission_package


def test_no_forced_variant_assignment():
    chapters = [{"_id": f"c{i}", "chapter_number": i} for i in range(1, 20)]
    assert detemplate.suggest_variants(chapters, {}) == {}
    assert not hasattr(detemplate, "assign_variants")


def test_global_cost_default_limit():
    assert effective_global_cost_limit({}) == 100.0
    assert effective_global_cost_limit({"global_cost_limit": 0}) == 100.0
    assert effective_global_cost_limit({"global_cost_limit": 5}) == 5.0
    assert model_priced({}) is False
    assert model_priced({"input_cost_per_1k": 0.1}) is True


@pytest.mark.anyio
async def test_budget_reservation_concurrent_no_overspend(api):
    db = api["db"]
    await db.set_setting("global_cost_limit", 10)
    async def one():
        try:
            rid = await reserve_budget(db, None, 6.0)
            return rid
        except BudgetExceeded:
            return None
    results = await asyncio.gather(*[one() for _ in range(5)])
    ok = [r for r in results if r]
    assert len(ok) == 1  # 6+6>10，并发只放行一个
    for rid in ok:
        await release_budget(db, rid)
    rid = await reserve_budget(db, None, 6.0)
    assert rid
    await release_budget(db, rid)


@pytest.mark.anyio
async def test_compliance_auto_pass_not_ok(api):
    db = api["db"]
    comp = {"passed": False, "auto_selected_pass": True, "version_number": 1}
    assert await _compliance_ok(db, {"version_count": 1}, comp) is False
    comp2 = {"passed": True, "version_number": 1}
    assert await _compliance_ok(db, {"version_count": 1}, comp2) is True


def test_select_best_prefers_compliance_passed():
    bad = {"compliance_passed": False, "critical_count": 0,
           "continuity_major_count": 0, "total": 99, "version_number": 2}
    good = {"compliance_passed": True, "critical_count": 0,
            "continuity_major_count": 0, "total": 60, "version_number": 1}
    assert select_best_candidate([bad, good]) is good


def test_short_package_compliance_blocked_no_copy():
    story = {"_id": "s1", "title": "t", "status": "ready",
             "content": "正文内容。" * 200,
             "risk_flags": ["合规未通过（平台红线）：阻断投稿包"],
             "submission_quality": {"passed": False, "score": 90,
                                    "elimination_reasons": [
                                        {"code": "compliance_redline",
                                         "label": "合规红线"}]}}
    pkg = build_submission_package(story)
    assert pkg["compliance_blocked"] is True
    assert pkg["copy_text"] == ""
