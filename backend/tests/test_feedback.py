"""真实数据闭环：回填/导入预览确认/校准/权重上下限回滚/阈值确认/隔离。"""
from __future__ import annotations

import pytest

from app import feedback as fb
from helpers import data

pytestmark = pytest.mark.anyio


def _rec(score, comp, genre="悬疑", signed="signed", revenue=1000, **kw):
    base = {"work_type": "short_story", "work_id": kw.pop("work_id", ""),
            "title": kw.pop("title", "测试篇"), "genre": genre, "platform": "番茄",
            "date": "2026-12-31", "published_at": "", "reads": 100000,
            "completion_rate": comp, "follow_rate": None,
            "signed_status": signed, "revenue": revenue, "currency": "CNY",
            "review_score": score, "dimensions": {"readability": score},
            "model_name": "m1", "cost": 10.0, "note": "", "source": "测试"}
    base.update(kw)
    return base


def test_parse_rate_and_number_tolerance():
    assert fb.parse_rate("62%") == 0.62
    assert fb.parse_rate(62) == 0.62
    assert fb.parse_rate(0.62) == 0.62
    assert fb.parse_rate("") is None
    snap = fb.normalize_snapshot({"work_type": "短故事", "title": "x",
                                  "reads": "12万", "revenue": "1,800",
                                  "signed_status": "已签约"})
    assert snap["work_type"] == "short_story"
    assert snap["reads"] == 120000 and snap["revenue"] == 1800
    assert snap["signed_status"] == "signed"


def test_import_parse_csv_and_tsv():
    rows, errors = fb.parse_import_text(
        "类型,标题,题材,阅读量,完读率,签约状态,收益\n"
        "短故事,诡案档案,悬疑推理,120000,62%,已签约,1800\n"
        "火星,坏行,悬疑,1,50%,已签约,1\n")
    assert len(rows) == 1 and rows[0]["completion_rate"] == 0.62
    assert errors and "第3行" in errors[0]
    rows2, errors2 = fb.parse_import_text(
        "类型\t标题\t阅读量\n长篇\t外门账房\t50万\n")
    assert not errors2 and rows2[0]["reads"] == 500000


def test_correlation_and_sample_gate():
    records = [_rec(80 + i * 2, 0.3 + i * 0.08) for i in range(6)]
    result = fb.analyze(records, {"quality_pass_score": 85,
                                  "short_story_pass_score": 88})
    assert result["correlation"]["score_vs_completion"] > 0.95
    assert result["correlation"]["conclusive"] is True
    small = fb.analyze(records[:2], {"short_story_pass_score": 88})
    assert small["correlation"]["conclusive"] is False
    assert "样本" in small["correlation"]["note"]
    sugg = small["threshold_suggestions"][1]
    assert sugg["suggested"] is None and "样本不足" in sugg["reason"]


def test_genre_weight_bounds_and_shrink():
    hot = [_rec(90, 0.9, genre="爆款题材", revenue=100000) for _ in range(2)]
    cold = [_rec(85, 0.2, genre="冷门题材", revenue=10) for _ in range(10)]
    all_records = hot + cold
    w_hot = fb.genre_weight(hot, all_records)
    w_cold = fb.genre_weight(cold, all_records)
    assert fb.WEIGHT_MIN <= w_cold < 1.0 < w_hot <= fb.WEIGHT_MAX
    cand = fb.apply_genre_weight({"genre": "爆款题材", "total_score": 80},
                                 {"爆款题材": 9.9})
    assert cand["genre_weight"] == fb.WEIGHT_MAX
    assert cand["base_total_score"] == 80
    assert cand["total_score"] == 100.0


def test_threshold_suggestion_needs_sample():
    rows = ([_rec(82, 0.3, signed="rejected") for _ in range(4)]
            + [_rec(90, 0.7, signed="signed") for _ in range(6)])
    sugg = fb.threshold_suggestions(rows, {"short_story_pass_score": 88})[1]
    assert sugg["conclusive"] is True
    assert sugg["suggested"] in (83.0, 85.0, 88.0, 90.0)


async def test_snapshot_import_preview_confirm_no_silent_overwrite(api):
    client, base = api["client"], api["api"]
    text = ("类型,标题,题材,阅读量,完读率,签约状态,收益,日期\n"
            "短故事,诡案档案,悬疑推理,120000,62%,已签约,1800,2026-12-31\n")
    preview = data(await client.post(f"{base}/feedback/import/preview",
                                     json={"text": text}))
    assert preview["total"] == 1 and preview["will_update_count"] == 0
    # 预览不落库
    overview = data(await client.get(f"{base}/feedback/overview"))
    assert overview["sample"]["works"] == 0
    res = data(await client.post(f"{base}/feedback/import/confirm", json={
        "rows": preview["rows"], "confirm_overwrite": False}))
    assert res["inserted"] == 1
    # 再次导入同键不确认覆盖 -> 跳过不静默覆盖
    preview2 = data(await client.post(f"{base}/feedback/import/preview",
                                      json={"text": text.replace("1800", "9999")}))
    assert preview2["will_update_count"] == 1
    res2 = data(await client.post(f"{base}/feedback/import/confirm", json={
        "rows": preview2["rows"], "confirm_overwrite": False}))
    assert res2["skipped"] == 1 and res2["updated"] == 0
    overview2 = data(await client.get(f"{base}/feedback/overview"))
    assert overview2["records"][0]["revenue"] == 1800
    res3 = data(await client.post(f"{base}/feedback/import/confirm", json={
        "rows": preview2["rows"], "confirm_overwrite": True}))
    assert res3["updated"] == 1
    overview3 = data(await client.get(f"{base}/feedback/overview"))
    assert overview3["records"][0]["revenue"] == 9999


async def test_weights_refresh_and_rollback(api):
    db = api["db"]
    for i in range(3):
        await fb.upsert_snapshot(db, {"work_type": "short_story",
                                      "work_id": f"s{i}", "title": f"爆款{i}",
                                      "genre": "悬疑推理", "reads": 200000,
                                      "completion_rate": 0.8, "revenue": 5000,
                                      "signed_status": "signed",
                                      "review_score": 90})
    for i in range(3):
        await fb.upsert_snapshot(db, {"work_type": "short_story",
                                      "work_id": f"c{i}", "title": f"冷门{i}",
                                      "genre": "冷门题材", "reads": 1000,
                                      "completion_rate": 0.1, "revenue": 5,
                                      "signed_status": "rejected",
                                      "review_score": 82})
    res = await fb.refresh_genre_weights(db)
    assert res["changed"] is True
    weights = await fb.current_genre_weights(db)
    assert weights["悬疑推理"] > 1.0 > weights["冷门题材"]
    adj = await db.col("feedback_adjustments").find_one({"kind": "genre_weights"})
    assert adj and adj["before"] == {}
    await fb.rollback_adjustment(db, adj["_id"])
    assert await fb.current_genre_weights(db) == {}


async def test_threshold_confirm_only_after_user_action(api):
    client, base, db = api["client"], api["api"], api["db"]
    settings = await db.get_settings()
    assert settings["short_story_pass_score"] == 88
    # 仅看建议不改线
    data(await client.get(f"{base}/feedback/overview"))
    assert (await db.get_settings())["short_story_pass_score"] == 88
    res = data(await client.post(f"{base}/feedback/threshold/confirm", json={
        "setting_key": "short_story_pass_score", "value": 86}))
    assert res["before"] == 88 and res["after"] == 86
    assert (await db.get_settings())["short_story_pass_score"] == 86
    adj = await db.col("feedback_adjustments").find_one({"kind": "threshold"})
    await fb.rollback_adjustment(db, adj["_id"])
    assert (await db.get_settings())["short_story_pass_score"] == 88


async def test_legacy_records_and_isolation(api):
    db = api["db"]
    await db.col("projects").insert_one(
        {"_id": "proj_fb", "name": "外门账房", "genre": "玄幻"})
    await db.col("performance_metrics").insert_one(
        {"_id": "m1", "project_id": "proj_fb", "date": "2026-12-30",
         "metric_type": "reads", "value": 800000, "source": "导入"})
    await db.col("performance_metrics").insert_one(
        {"_id": "m2", "project_id": "proj_fb", "date": "2026-12-30",
         "metric_type": "revenue", "value": 3200, "source": "导入"})
    await db.col("short_stories").insert_one(
        {"_id": "ss_fb", "title": "诡案档案", "genre": "悬疑推理",
         "submission_status": "signed",
         "submission_metrics": {"reads": 120000, "income": 1800},
         "submission_quality": {"score": 89.9}})
    records = await fb.collect_records(db)
    by_type = {r["work_type"]: r for r in records}
    assert by_type["novel"]["reads"] == 800000
    assert by_type["novel"]["revenue"] == 3200
    assert by_type["short_story"]["review_score"] == 89.9
    assert by_type["short_story"]["signed_status"] == "signed"
    # 统一快照不污染原集合
    await fb.upsert_snapshot(db, {"work_type": "toutiao", "work_id": "tt1",
                                  "title": "热点解读", "genre": "社会",
                                  "reads": 50000, "completion_rate": 0.4})
    assert await db.col("toutiao_works").count_documents({}) == 0
    assert await db.col("performance_snapshots").count_documents({}) == 1
    hint = fb.completion_drop_hint(
        [{"work_type": "novel", "work_id": "proj_fb",
          "completion_rate": 0.2, "follow_rate": None, "reads": 10}], "proj_fb")
    assert hint["level"] == "主要可能"
    assert fb.completion_drop_hint([], "proj_fb") is None


def test_frontend_feedback_page_wired():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    vue = (root / "frontend/src/views/Feedback.vue").read_text(encoding="utf-8")
    router = (root / "frontend/src/router.ts").read_text(encoding="utf-8")
    assert "数据闭环" in router and "Feedback.vue" in router
    for marker in ("批量导入", "预览解析", "确认导入", "阈值建议",
                   "确认调整为", "回滚", "题材真实排行"):
        assert marker in vue, marker
