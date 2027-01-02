"""全仓审计模块/安全/字段 P0/P1 回归（短故事 fencing、海外/头条并发、
反馈快照唯一、脱敏、422/413、URL 校验、设置校验、导出配额等）。"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from app import feedback as fb
from app import overseas as ov
from app import short_story as ss
from app import toutiao as tt
from app.main import app
from app.netguard import validate_http_url
from app.production import LeaseLost
from app.security import RedactingLogFilter, redact
from app.utils import new_id, now, parse_csv_text, serialize, to_csv_text
from helpers import data

pytestmark = pytest.mark.anyio


# ---------- 脱敏 / 序列化 / CSV / URL ----------
def test_redact_vendor_prefixes_and_log_stack():
    secret = "nvapi-abcdefghijklmnop123456"
    assert secret not in redact(f"key={secret} xai-abcdefghijklmnop")
    assert "abcdefghijklmnop" not in redact("AIzaSyA1234567890abcdefghijklmnopqrstu")
    try:
        raise RuntimeError(f"upstream failed {secret}")
    except RuntimeError:
        import sys
        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "boom %s", (secret,),
            sys.exc_info())
    assert RedactingLogFilter().filter(record)
    assert secret not in (record.exc_text or "")
    assert secret not in str(record.args)


def test_serialize_strips_internal_and_relativizes_paths():
    out = serialize({
        "_id": "x", "dedupe_key": "d", "snapshot_key": "s",
        "toutiao_dedupe_key": "t", "generation_key": "g",
        "archive_path": "/home/u/NovelFactory/data/archives/a.md",
        "package_path": "C:\\NovelFactory\\data\\packages\\p1",
        "title": "t"})
    assert "dedupe_key" not in out and "snapshot_key" not in out
    assert "toutiao_dedupe_key" not in out and "generation_key" not in out
    assert out["archive_path"] == "data/archives/a.md"
    assert out["package_path"] == "data/packages/p1"


def test_csv_formula_leading_space_bom_and_row_cap():
    text = to_csv_text(
        [{"a": " =cmd|' /C calc'!A0"}, {"a": "\ufeff@SUM(1+1)"},
         {"a": "  -2+3"}, {"a": "-5"}],
        ["a"])
    lines = text.splitlines()[1:]
    assert lines[0].startswith("'") or lines[0].startswith('"\'')
    assert "@SUM" in lines[1] and "'" in lines[1]
    assert "'" in lines[2]
    assert lines[3] == "-5"
    with pytest.raises(ValueError):
        parse_csv_text("a\n" + "\n".join(str(i) for i in range(10)),
                       max_rows=5)


def test_validate_http_url():
    assert validate_http_url(" https://example.com/x ") == \
        "https://example.com/x"
    # 带 #片段的分享链接去掉片段放行，不拒绝（Qin 头条来源链接实证）
    assert validate_http_url("https://e.com/#frag") == "https://e.com/"
    for bad in ("javascript:alert(1)", "ftp://x.com", "https://",
                "https://user:pass@example.com/"):
        with pytest.raises(ValueError):
            validate_http_url(bad)


async def test_keenable_trust_env_redirect_and_size_cap(monkeypatch):
    from app import keenable
    captured = {}

    class FakeStream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_bytes(self):
            yield b"x" * (keenable.MAX_RESPONSE_BYTES + 1)

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *a, **kw):
            return FakeStream()

    monkeypatch.setenv("KEENABLE_API_KEY", "test-key")
    monkeypatch.setattr(keenable.httpx, "AsyncClient", FakeClient)
    assert await keenable.market_search(["悬疑"]) == ""
    assert captured["trust_env"] is False
    assert captured["follow_redirects"] is False


# ---------- 主入口：422/413/安全头/report.md ----------
async def test_validation_422_chinese_no_input_echo(api):
    client, base = api["client"], api["api"]
    secret = "nvapi-should-not-echo-123456"
    r = await client.post(base + "/toutiao/works",
                          json={"title": 123, "domain": secret})
    assert r.status_code == 422
    assert secret not in r.text
    assert "填写有误" in r.json()["detail"]
    assert "title" not in r.json()["detail"]  # 不直出英文字段名
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"


async def test_413_detail_shape_and_report_md_guard(api):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        r = await c.get(
            "/api/publishing/projects/p1/precheck/report.md")
        assert r.status_code == 403  # 无自定义头拒绝
        big = await c.post("/api/feedback/import/preview",
                           content=b"x" * (16 * 1024 * 1024 + 1),
                           headers={"X-NovelFactory-Client": "t",
                                    "Content-Type": "application/json"})
        assert big.status_code == 413
        assert set(big.json()) == {"detail"}


# ---------- 反馈 ----------
def test_feedback_bad_date_dirty_and_empty_genre_weight():
    with pytest.raises(ValueError):
        fb.normalize_snapshot({"work_type": "novel", "title": "x",
                               "date": "2026-13-40"})
    rows, errors = fb.parse_import_text(
        "类型,标题,日期,收益\n短故事,甲,not-a-date,100\n短故事,乙,2026-12-31,100")
    assert len(rows) == 1 and errors
    cand = fb.apply_genre_weight(
        {"genre": "", "total_score": 80},
        {"悬疑": 1.25, "脏": "abc", "空": None, "布尔": True})
    assert cand["genre_weight"] == 1.0 and cand["total_score"] == 80
    assert fb.sanitize_weights({"a": "1.1", "b": float("nan"),
                                "": 1.2, "c": True}) == {"a": 1.1}
    snap = fb.normalize_snapshot({"work_type": "short_story", "title": "x",
                                  "income": 42, "reads": -5,
                                  "review_score": 999})
    assert snap["revenue"] == 42 and snap["income"] == 42
    assert snap["reads"] is None and snap["review_score"] is None


async def test_feedback_snapshot_atomic_unique_no_clear(db):
    raw = {"work_type": "short_story", "work_id": "s1", "title": "甲",
           "genre": "悬疑", "date": "2026-12-31", "reads": 100,
           "revenue": 50, "signed_status": "signed"}
    results = await asyncio.gather(
        *[fb.upsert_snapshot(db, dict(raw)) for _ in range(5)])
    assert await db.col("performance_snapshots").count_documents({}) == 1
    assert {r["status"] for r in results} <= {"inserted", "updated"}
    # 空值不清空
    await fb.upsert_snapshot(db, {"work_type": "short_story",
                                  "work_id": "s1", "date": "2026-12-31",
                                  "reads": None, "genre": "",
                                  "signed_status": ""})
    doc = await db.col("performance_snapshots").find_one({})
    assert doc["reads"] == 100 and doc["genre"] == "悬疑"
    assert doc["signed_status"] == "signed" and doc["revenue"] == 50


async def test_feedback_stock_dedupe_and_rollback_guard(db):
    for i, reads in enumerate((10, 20)):
        await db.col("performance_snapshots").insert_one({
            "_id": f"dup{i}", "work_type": "novel", "work_id": "p1",
            "title": "甲", "date": "2026-12-31", "reads": reads,
            "genre": "玄幻" if i == 0 else "",
            "updated_at": now()})
    await fb.ensure_snapshot_index(db)
    docs = [d async for d in db.col("performance_snapshots").find({})]
    assert len(docs) == 1 and docs[0]["snapshot_key"]
    # 回滚守卫：权重已被后续调整时旧记录不可回滚
    await db.set_setting("feedback_genre_weights", {"悬疑": 1.1})
    await db.col("feedback_adjustments").insert_one({
        "_id": "adj_old", "kind": "genre_weights",
        "before": {}, "after": {"悬疑": 1.0}, "created_at": now()})
    with pytest.raises(ValueError, match="后续调整"):
        await fb.rollback_adjustment(db, "adj_old")
    assert await fb.current_genre_weights(db) == {"悬疑": 1.1}


def test_feedback_import_row_cap():
    text = "类型,标题\n" + "\n".join(
        f"短故事,篇{i}" for i in range(fb.MAX_IMPORT_ROWS + 5))
    rows, errors = fb.parse_import_text(text)
    assert len(rows) == fb.MAX_IMPORT_ROWS
    assert any("截断" in e for e in errors)


# ---------- 海外 ----------
async def test_overseas_concurrent_chapters_and_blocked_manuscript(db):
    work = await ov.create_work(
        db, trope_key="fated_mates_werewolf",
        llm_caller=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError()))

    async def caller(db_, **kw):
        await asyncio.sleep(0.05)
        return {"content": "She opened the door. \"Never,\" he said. "
                           "But the secret waited tomorrow. " * 20}

    await asyncio.gather(
        ov.generate_chapter(db, work["id"], chapter_number=1,
                            llm_caller=caller),
        ov.generate_chapter(db, work["id"], chapter_number=2,
                            llm_caller=caller))
    doc = await db.col("overseas_works").find_one({"_id": work["id"]})
    assert sorted(c["number"] for c in doc["chapters"]) == [1, 2]
    doc["chapters"][0]["compliance"] = {"blocked": True}
    doc["chapters"][0]["text"] = "BLOCKED-TEXT"
    pkg = ov.build_publish_package(doc)
    assert "BLOCKED-TEXT" not in pkg["manuscript"]
    assert pkg["blocked_chapters"] == [1]
    assert pkg["chapter_count"] == 1 and pkg["total_chapter_count"] == 2
    # 删除后不假成功
    await db.col("overseas_works").delete_one({"_id": work["id"]})
    with pytest.raises(ValueError):
        await ov.record_performance(db, work["id"], date="2026-12-31")
    with pytest.raises(ValueError):
        await ov.generate_chapter(db, work["id"], chapter_number=3,
                                  llm_caller=caller)


async def test_seed_concurrent_no_crash(db):
    await asyncio.gather(tt.ensure_preset_sources(db),
                         tt.ensure_preset_sources(db),
                         ov.ensure_preset_sources(db),
                         ov.ensure_preset_sources(db))
    assert await db.col("toutiao_sources").count_documents(
        {"is_preset": True}) >= 10
    assert await db.col("overseas_sources").count_documents(
        {"is_preset": True}) == len(ov.PRESET_SOURCES)


# ---------- 头条 ----------
async def test_toutiao_topic_unique_and_stock_dedupe(db):
    await db.col("toutiao_entries").insert_one({
        "_id": "tt_e1", "platform": "头条", "domain": "社会",
        "title": "热点事件甲", "rank": 1, "heat_score": 90,
        "source_url": "javascript:alert(1)",
        "collected_at": now(), "first_seen_at": now(),
        "created_at": now(), "updated_at": now()})
    await asyncio.gather(tt.generate_topics(db, top_n=1),
                         tt.generate_topics(db, top_n=1))
    cands = [c async for c in db.col("topic_candidates").find(
        {"source": "头条热点"})]
    assert len(cands) == 2  # 热点只生成微头条观点/资讯解读两类
    assert all(c["evidence"]["source_url"] == "" for c in cands)
    # 存量重复候选去重
    dup = dict(cands[0])
    dup["_id"] = "dup_cand"
    dup.pop("toutiao_dedupe_key", None)
    await db.col("topic_candidates").insert_one(dup)
    db._nf_toutiao_index_ready = False
    await tt.ensure_indexes(db)
    assert await db.col("topic_candidates").count_documents(
        {"source": "头条热点"}) == 2


async def test_collect_mutex(db):
    async def slow_fetcher(url):
        await asyncio.sleep(0.2)
        return "<html></html>", url

    first = asyncio.create_task(tt.collect(db, fetcher=slow_fetcher))
    await asyncio.sleep(0.05)
    second = await tt.collect(db, fetcher=slow_fetcher)
    assert second.get("already_running") is True
    await first


# ---------- 短故事 fencing ----------
def _story_doc(**kw):
    doc = {"_id": "story_fence", "title": "甲", "genre": "悬疑推理",
           "target_tier": "ultra_short", "target_words": 12000,
           "status": "generating", "stage": "generating",
           "submission_status": "not_submitted", "outline": None,
           "content": "", "active_task_id": "task_other",
           "created_at": now(), "updated_at": now()}
    doc.update(kw)
    return doc


async def test_short_story_fencing_claim_and_failed(db):
    await db.col("short_stories").insert_one(_story_doc())
    task = {"_id": "task_mine", "project_id": "story_fence",
            "payload": {"story_id": "story_fence"}, "checkpoint": {},
            "created_at": now()}
    with pytest.raises(LeaseLost):
        await ss.produce_short_story(db, task)
    doc = await db.col("short_stories").find_one({"_id": "story_fence"})
    assert doc["active_task_id"] == "task_other"
    # 旧任务失败副作用不覆盖新认领
    await ss.mark_story_failed(db, task, "旧任务失败")
    doc = await db.col("short_stories").find_one({"_id": "story_fence"})
    assert doc["status"] == "generating"
    # 删除后版本不落孤儿
    await db.col("short_stories").delete_one({"_id": "story_fence"})
    with pytest.raises(LeaseLost):
        await ss._add_short_version(db, "story_fence", 1, "甲", "正文",
                                    "draft", "task_mine")
    assert await db.col("short_story_versions").count_documents({}) == 0


async def test_short_story_generate_checkpoint_atomic_and_revenue(api):
    client, base, db = api["client"], api["api"], api["db"]
    await db.col("short_stories").insert_one(_story_doc(
        _id="story_gen", status="failed", active_task_id=None,
        content="已有正文", actual_words=9000))
    await db.col("agent_tasks").insert_one({
        "_id": "task_prev", "project_id": "story_gen",
        "task_type": "write_short_story", "status": "FAILED",
        "payload": {"story_id": "story_gen"},
        "checkpoint": {"stage": "review", "current_content": "已有正文"},
        "created_at": now(), "updated_at": now()})
    res = data(await client.post(base + "/short-stories/story_gen/generate"))
    assert res["created"] is True
    # 入队即带 checkpoint（非入队后补写）
    assert res["task"]["checkpoint"]["stage"] == "review"
    assert res["story"]["active_task_id"] == res["task"]["id"]
    # 并发重复 generate 返回同一活跃任务
    again = data(await client.post(
        base + "/short-stories/story_gen/generate"))
    assert again["created"] is False
    assert again["task"]["id"] == res["task"]["id"]
    # revenue 字段兼容（前端发 revenue）
    await db.col("agent_tasks").update_one(
        {"_id": res["task"]["id"]}, {"$set": {"status": "FAILED"}})
    # 标已签约须门禁全过：补齐达标正文与审查数据再回填
    _dims = {k: 90.0 for k in ("hook", "unlock", "conflict", "reversal",
                               "ending", "continuity", "water", "typo",
                               "compliance", "tier")}
    _metrics = {"score": 92.0, "submission_score": 92.0,
                "review_total": 92.0, "pass_score": 88.0,
                "dimensions": _dims, "elimination_reasons": [],
                "passed": True, "passed_submission_line": True}
    await db.col("short_stories").update_one(
        {"_id": "story_gen"},
        {"$set": {"status": "ready", "active_task_id": None,
                  "content": "\n\n".join(
                      ["她推开门，账本就在桌上，真相一步步逼近。" * 20] * 30),
                  "actual_words": 10800,
                  "submission_quality": _metrics,
                  "reviews": [{"round": 1, "passed": True,
                               "metrics": _metrics}]}})
    out = data(await client.post(
        base + "/short-stories/story_gen/submission-status",
        json={"submission_status": "signed",
              "metrics": {"reads": 100, "revenue": 88.5}}))
    assert out["submission_metrics"]["revenue"] == 88.5
    assert out["submission_metrics"]["income"] == 88.5


async def test_short_story_delete_no_orphans(api):
    client, base, db = api["client"], api["api"], api["db"]
    await db.col("short_stories").insert_one(_story_doc(
        _id="story_del", status="draft", active_task_id=None))
    await db.col("short_story_versions").insert_one(
        {"_id": "v1", "story_id": "story_del", "version_number": 1})
    await db.col("agent_runs").insert_one(
        {"_id": "r1", "project_id": "story_del"})
    r = await client.delete(base + "/short-stories/story_del")
    assert r.status_code == 200, r.text
    assert await db.col("short_stories").count_documents({}) == 0
    assert await db.col("short_story_versions").count_documents({}) == 0
    assert await db.col("agent_runs").count_documents({}) == 0


# ---------- 设置 / 发布 URL / 来源 URL / health / agent_runs ----------
async def test_settings_dict_and_interval_validation(api):
    client, base = api["client"], api["api"]
    bad = await client.put(base + "/settings", json={"values": {
        "feedback_genre_weights": {"悬疑": "abc"}}})
    assert bad.status_code == 400
    bad2 = await client.put(base + "/settings", json={"values": {
        "toutiao_collect_interval_hours": 999}})
    assert bad2.status_code == 400
    ok_r = await client.put(base + "/settings", json={"values": {
        "feedback_genre_weights": {"悬疑": 1.1},
        "overseas_collect_interval_hours": 12}})
    assert ok_r.status_code == 200, ok_r.text
    assert data(ok_r)["feedback_genre_weights"] == {"悬疑": 1.1}


async def test_publishing_url_alias_and_validation(api):
    client, base, db = api["client"], api["api"], api["db"]
    await db.col("publishing_records").insert_one({
        "_id": "rec1", "project_id": "p1", "chapter_id": "missing",
        "job_id": "j1", "chapter_number": 1, "status": "PUBLISH_PENDING",
        "created_at": now()})
    bad = await client.post(
        base + "/publishing/records/rec1/mark-published",
        json={"url": "javascript:alert(1)"})
    assert bad.status_code == 400
    ok_r = await client.post(
        base + "/publishing/records/rec1/mark-published",
        json={"external_url": "https://fanqienovel.com/page/1"})
    assert ok_r.status_code == 200, ok_r.text
    out = data(ok_r)
    assert out["external_url"] == "https://fanqienovel.com/page/1"
    assert out["url"] == out["external_url"]
    assert out["published_url"] == out["external_url"]


async def test_source_url_validation_and_health_redact(api):
    client, base, db = api["client"], api["api"], api["db"]
    bad = await client.post(base + "/market/sources", json={
        "name": "坏来源", "url": "javascript:alert(1)"})
    assert bad.status_code == 400
    db.index_errors = ["mongodb://user:pass123@127.0.0.1:27017 "
                       "nvapi-abcdefghijklmnop1234"]
    health = data(await client.get(base + "/health"))
    joined = " ".join(health["index_errors"])
    assert "pass123" not in joined and "nvapi-abc" not in joined
    await db.col("agent_runs").insert_one({
        "_id": "run1", "agent": "writer", "project_id": "p1",
        "error": "failed nvapi-abcdefghijklmnop123456",
        "created_at": now()})
    runs = data(await client.get(base + "/agents/runs"))
    assert "nvapi-abc" not in str(runs)


async def test_export_prune_quota(api, monkeypatch):
    from app import config
    from app.export import prune_exports
    monkeypatch.setenv("NF_EXPORT_KEEP", "2")
    made = []
    for i in range(4):
        d = config.EXPORT_DIR / f"prune_test_{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text("{}", encoding="utf-8")
        (d.with_suffix(".zip")).write_bytes(b"zip")
        made.append(d)
    removed = prune_exports()
    assert removed >= 2
    remaining = [d for d in made if d.exists()]
    assert len(remaining) == 2
