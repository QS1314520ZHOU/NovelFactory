"""海外模块：采集mock/套路归类热度/题材映射/本地化改编/英文校对/
合规分级/发布包AI披露/复盘/数据隔离/正文不带模型归属。"""
from __future__ import annotations

import pytest

from app import overseas as ov
from helpers import data

pytestmark = pytest.mark.anyio

HTML = """<html><body><ul>
<li><a href="/dp/1">Rejected by the Alpha: Fated Mates Werewolf Romance</a></li>
<li><a href="/dp/2">The Billionaire's Contract Marriage</a></li>
<li><a href="/dp/3">A Quiet Village Cookbook</a></li>
</ul></body></html>"""


def test_classify_and_mapping():
    assert ov.classify_trope("Rejected by the Alpha Werewolf") == \
        "fated_mates_werewolf"
    assert ov.classify_trope("My Billionaire CEO Husband") == \
        "billionaire_contract_marriage"
    assert ov.classify_trope("A Quiet Village Cookbook") is None
    mapping = ov.mapping_suggestions([
        {"trope_key": "fated_mates_werewolf", "heat_score": 90,
         "rank_delta": 3, "platform": "Dreame", "title": "Alpha Mate"}])
    wolf = next(m for m in mapping if m["domestic"] == "都市异能/灵异")
    assert wolf["tropes"][0]["evidence_count"] == 1
    assert all(len(t["keywords"]) == 7 for t in ov.TROPE_LIBRARY)


async def test_collect_mock_failure_trace_and_heat(api):
    db = api["db"]
    await ov.ensure_preset_sources(db)
    await db.col("overseas_sources").update_many(
        {}, {"$set": {"enabled": False}})
    await db.col("overseas_sources").update_many(
        {"seed_key": {"$in": ["wattpad_romance", "dreame_ranking"]}},
        {"$set": {"enabled": True}})

    async def fetcher(url):
        if "dreame" in url:
            raise ov.MarketFetchError("robots 禁止采集，已跳过")
        return HTML, url

    res = await ov.collect(db, fetcher=fetcher)
    assert res["inserted"] == 3
    failed = [r for r in res["results"] if r["status"] == "failed"]
    assert failed and "robots" in failed[0]["error"]
    entry = await db.col("overseas_entries").find_one(
        {"title": {"$regex": "Rejected by the Alpha"}})
    assert entry["trope_key"] == "fated_mates_werewolf"
    ov_data = await ov.overview(db)
    assert ov_data["trope_heat"][0]["trope_key"] in (
        "fated_mates_werewolf", "billionaire_contract_marriage")
    assert ov_data["mapping"] and ov_data["tropes"]


async def test_create_work_adapt_and_isolation(api):
    db = api["db"]
    await db.col("projects").insert_one({
        "_id": "proj_cn_1", "title": "豪门契约妻", "genre": "豪门总裁",
        "premise": "女主为救家族签下契约婚姻，假戏真做后身份反转。"})

    async def fake_json(db_, **kw):
        assert "never" in kw["system"] and "translate" in kw["system"]
        return {"parsed": {
                    "title_candidates": ["Married to the Billionaire"],
                    "title_cn": "嫁给亿万富翁（中文暂定）",
                    "summary_cn": "女主为救家族签下契约婚姻，却在假戏中动了真心。",
                    "subtitle": "A contract marriage romance",
                    "blurb": "She signed the contract to save her family.",
                    "characters": [{"name": "Elena Hart", "role": "heroine"}],
                    "setting": "Manhattan",
                    "chapters": [{"number": 1, "title": "The Contract",
                                  "beat": "She signs",
                                  "summary_cn": "女主签下契约，条款里埋着陷阱。",
                                  "hook": "条款埋雷",
                                  "paywall": False}]},
                "model_name": "test-model", "model_display_name": "测试模型",
                "usage": {"prompt_tokens": 10, "completion_tokens": 20}}

    work = await ov.create_work(
        db, trope_key="billionaire_contract_marriage", platform="KDP",
        source_type="adapt_project", source_id="proj_cn_1",
        llm_caller=fake_json)
    assert work["outline"]["generated_by"] == "llm"
    assert work["outline_attribution"]["model_name"] == "test-model"
    assert work["source_title"] == "豪门契约妻"
    assert work["title_cn"] == "嫁给亿万富翁（中文暂定）"
    assert "契约婚姻" in work["summary_cn"]
    assert work["status_cn"] == "英文大纲完成，尚未生成正文"
    assert [s["state"] for s in work["progress"]] == [
        "done", "current", "todo", "todo"]
    # 数据隔离：不建长篇章节、不回写中文项目
    assert await db.col("chapters").count_documents({}) == 0
    proj = await db.col("projects").find_one({"_id": "proj_cn_1"})
    assert "outline" not in proj
    # 模型失败降级模板骨架并明示
    async def boom(db_, **kw):
        raise RuntimeError("no model")
    work2 = await ov.create_work(
        db, trope_key="fated_mates_werewolf", platform="Dreame",
        premise_cn="被命定伴侣拒绝后逆袭", llm_caller=boom)
    assert work2["outline"]["generated_by"] == "template"


def test_english_proof_and_compliance():
    bad = 'She walked walked into the room . "Hello," she said. 这是中文。'
    proof = ov.english_proof_check(bad)
    labels = {i["label"] for i in proof["issues"]}
    assert "中文残留（直译痕迹）" in labels
    assert "重复词" in labels
    good = ('"You signed the contract, Elena," Damian said. '
            '"Then honor it." She lifted her chin. "I intend to." '
            "But the secret in clause nine could destroy them both tonight.")
    q = ov.english_quality_score(good, target_words=40)
    assert q["total_score"] > 60
    assert q["dimensions"]["cliffhanger"] >= 55
    # 未成年性内容硬拦截
    blocked = ov.overseas_compliance_check(
        "The sixteen year old schoolgirl was naked in his bed.",
        rating="explicit")
    assert blocked["blocked"] and not blocked["passed"]
    # 成人描写与清水不匹配
    mismatch = ov.overseas_compliance_check(
        "He fucked her against the wall.", rating="clean")
    assert not mismatch["passed"]
    assert mismatch["ai_disclosure_required"] is True


async def test_chapter_package_performance(api):
    db = api["db"]

    async def fake_json(db_, **kw):
        return {"parsed": {
                    "title_candidates": ["Rejected by the Alpha"],
                    "subtitle": "A fated mates romance",
                    "blurb": "Rejected by her mate, she returns stronger.",
                    "characters": [{"name": "Aria Vale", "role": "heroine"}],
                    "setting": "Moonrise Pack territory",
                    "chapters": [{"number": 1, "title": "The Rejection",
                                  "beat": "Mate rejects her",
                                  "hook": "当众拒绝", "paywall": False}]},
                "model_name": "outline-model", "usage": {}}

    work = await ov.create_work(
        db, trope_key="fated_mates_werewolf", platform="Dreame",
        premise_cn="狼人女主被拒绝后逆袭", llm_caller=fake_json)

    async def fake_llm(db_, **kw):
        return {"content": (
                    '"I reject you, Aria Vale," Alpha Kael said before the '
                    'whole pack. The mate bond snapped like a wire in her '
                    'chest. "Then watch me become the Luna you beg for," '
                    "she whispered. But the secret her mother buried was "
                    "already digging its way out of the grave tonight."),
                "model_name": "writer-model", "model_display_name": "主笔模型",
                "usage": {"prompt_tokens": 100, "completion_tokens": 80}}

    chapter = await ov.generate_chapter(
        db, work["id"], chapter_number=1, llm_caller=fake_llm)
    assert chapter["attribution"]["model_name"] == "writer-model"
    assert chapter["quality"]["total_score"] > 0
    assert chapter["compliance"]["passed"]

    saved = await db.col("overseas_works").find_one({"_id": work["id"]})
    pkg = ov.build_publish_package(saved)
    assert len(pkg["keywords"]) == 7
    assert "AI disclosure" in pkg["ai_disclosure"]
    assert "2560" in pkg["cover_spec"]
    assert "Payoneer" in " ".join(pkg["checklist"])
    assert set(pkg["platform_differences"]) == {"KDP", "Webnovel", "Dreame"}
    # 正文不带模型归属
    assert "writer-model" not in pkg["manuscript"]
    assert "outline-model" not in pkg["manuscript"]

    await ov.record_performance(db, work["id"], date="2026-12-31",
                                sales=12, reads=340, revenue_usd=41.5)
    ov_data = await ov.overview(db)
    perf = ov_data["performance_by_trope"][0]
    assert perf["revenue_usd"] == 41.5 and perf["sales"] == 12


async def test_overseas_api_flow(api):
    client = api["client"]
    r = await client.get("/api/overseas/overview")
    assert r.status_code == 200
    body = data(r)
    assert body["tropes"] and body["mapping"]
    r = await client.post("/api/overseas/works", json={
        "trope_key": "mafia_romance", "platform": "KDP",
        "premise_cn": "联姻抵债，危险男主", "rating": "explicit"})
    assert r.status_code == 200
    work = data(r)
    r = await client.get(f"/api/overseas/works/{work['id']}/package")
    assert r.status_code == 200
    assert len(data(r)["keywords"]) == 7
    r = await client.post("/api/overseas/works", json={
        "trope_key": "not_a_trope"})
    assert r.status_code == 400


async def test_source_migration_replaces_dead_presets(api):
    """存量旧 KDP/Webnovel 预置行自动删除，新源补齐，自建源不动。"""
    db = api["db"]
    await db.col("system_settings").insert_one({"_id": ov.SEED_MARKER_ID})
    for key in ov.RETIRED_SEED_KEYS:
        await db.col("overseas_sources").insert_one({
            "_id": f"ovsrc_seed_{key}", "seed_key": key, "name": "旧源",
            "platform": "KDP", "url": "https://example.com/old",
            "enabled": True, "is_preset": True, "health_status": "异常",
            "last_error": "HTTP 非 200", "last_entry_count": 0})
    await db.col("overseas_sources").insert_one({
        "_id": "ovsrc_custom", "seed_key": "kdp_romance", "name": "自建源",
        "platform": "KDP", "url": "https://example.com/custom",
        "enabled": True, "is_preset": False, "health_status": "未采集",
        "last_error": "", "last_entry_count": 0})
    await ov.ensure_preset_sources(db)
    keys = {s["seed_key"] async for s in db.col("overseas_sources").find({})}
    assert not (set(ov.RETIRED_SEED_KEYS) & keys - {"kdp_romance"})
    assert {p["seed_key"] for p in ov.PRESET_SOURCES} <= keys
    custom = await db.col("overseas_sources").find_one({"_id": "ovsrc_custom"})
    assert custom is not None
    # 迁移只跑一次：停用的新源不复活
    await db.col("overseas_sources").update_one(
        {"seed_key": "wattpad_romance"}, {"$set": {"enabled": False}})
    assert await ov.ensure_preset_sources(db) == 0
    row = await db.col("overseas_sources").find_one(
        {"seed_key": "wattpad_romance"})
    assert row["enabled"] is False


def test_apple_books_json_parse():
    """Apple Books 官方榜单 JSON（name/artistName/genres）可解析。"""
    import json as _json

    from app.market_auto import parse_ranking_html
    payload = {"feed": {"title": "Top Paid", "results": [
        {"name": "The Billionaire's Contract Marriage",
         "artistName": "Jane Doe", "url": "https://books.apple.com/us/book/1",
         "genres": [{"name": "Books"}, {"name": "Romance"}]},
        {"name": "Rejected by the Alpha", "artistName": "Mary Roe",
         "url": "https://books.apple.com/us/book/2",
         "genres": [{"name": "Romance"}]}]}}
    items = parse_ranking_html(_json.dumps(payload),
                               base_url="https://rss.marketingtools.apple.com/")
    titles = [i["title"] for i in items]
    assert "The Billionaire's Contract Marriage" in titles
    assert "Rejected by the Alpha" in titles
    first = next(i for i in items if i["title"].startswith("The Billionaire"))
    assert first["author"] == "Jane Doe" and first["genre"] == "Romance"


async def test_stock_work_chinese_card_and_summary_generation(api):
    """存量英文卡补中文层：缺失明示，生成后落库，章节摘要同步。"""
    db = api["db"]
    await db.col("overseas_works").insert_one({
        "_id": "ovwork_stock", "trope_key": "fated_mates_werewolf",
        "trope_name_cn": "狼人命定伴侣", "platform": "KDP",
        "source_type": "original", "source_id": "", "source_title": "",
        "premise_cn": "", "rating": "steamy", "target_chapters": 60,
        "chapter_words": 1500, "status": "writing",
        "outline": {
            "title_candidates": ["Moonless Mate"],
            "blurb": "Rejected by her fated mate, a healer flees.",
            "characters": [{"name": "Elara Vance", "role": "heroine"}],
            "chapters": [{"number": 1, "title": "The Rejection",
                          "beat": "Public rejection", "hook": "当众拒绝"}],
            "generated_by": "llm"},
        "outline_attribution": {"model_name": "qwen3.5-397b"},
        "chapters": [{
            "number": 1, "title": "The Rejection",
            "text": "Elara stood beneath the blood moon.",
            "word_count": 1513, "quality": {"total_score": 88},
            "compliance": {"blocked": False},
            "attribution": {"model_name": "writer-model"}}],
        "performance": []})

    overview = await ov.overview(db)
    row = next(w for w in overview["works"] if w["id"] == "ovwork_stock")
    assert row["title_cn"] == "狼人命定伴侣（中文暂定）"
    assert row["summary_cn"] == ""
    assert row["summary_source"] == "尚未生成中文梗概"
    assert row["status_cn"] == "已生成 1/60 章"
    assert "第 2 章" in row["next_step"]
    assert [s["label"] for s in row["progress"]] == [
        "大纲", "章节", "发布包", "回填"]
    assert row["chapter_summaries"][0]["summary_cn"] == "当众拒绝"
    assert "text" not in row["chapter_summaries"][0]

    async def fake_summary(db_, **kw):
        assert "Moonless Mate" in kw["user"]
        return {"parsed": {
                    "title_cn": "无月之伴（中文暂定）",
                    "summary_cn": "女治疗师被命定伴侣当众拒绝后逃离族群，"
                                  "却发现自己的血脉藏着族群秘密。",
                    "chapters": [{"number": 1,
                                  "summary_cn": "女主在血月仪式上被当众拒绝。"}]},
                "model_name": "summary-model", "usage": {}}

    updated = await ov.generate_summary_cn(
        db, "ovwork_stock", llm_caller=fake_summary)
    assert updated["title_cn"] == "无月之伴（中文暂定）"
    assert "血脉" in updated["summary_cn"]
    assert updated["chapter_summaries"][0]["summary_cn"] == \
        "女主在血月仪式上被当众拒绝。"
    saved = await db.col("overseas_works").find_one({"_id": "ovwork_stock"})
    assert saved["summary_cn"] == updated["summary_cn"]
    assert saved["chapters"][0]["summary_cn"].startswith("女主")
    assert saved["summary_attribution"]["model_name"] == "summary-model"

    async def bad_summary(db_, **kw):
        return {"parsed": {"title_cn": "Moonless Mate",
                           "summary_cn": "English only"}, "usage": {}}

    with pytest.raises(ValueError, match="未返回合格中文"):
        await ov.generate_summary_cn(
            db, "ovwork_stock", llm_caller=bad_summary)


def test_overseas_work_card_frontend_chinese_layer():
    from pathlib import Path

    vue = (Path(__file__).resolve().parents[2]
           / "frontend/src/views/Overseas.vue").read_text(encoding="utf-8")
    for text in ("中文梗概", "生成中文梗概", "英文简介（发布时给海外读者看）",
                 "展开英文简介", "下一步：", "已生成章节",
                 "中文摘要", "英文正文", "发布后回填数据",
                 "work-progress", "-webkit-line-clamp: 2",
                 "/summary-cn", "openChapter"):
        assert text in vue
