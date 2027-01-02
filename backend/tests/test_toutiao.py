"""头条创作：热度分/跨平台/过期降权/关注权重/两类选题/发布包/合规/采集mock。"""
from __future__ import annotations

import pytest

from app import toutiao as tt
from helpers import data

pytestmark = pytest.mark.anyio

HTML = """<html><body><ul>
<li><a href="/article/1">某地出台新政策引关注</a></li>
<li><a href="/article/2">国产芯片取得新突破</a></li>
</ul></body></html>"""


def test_heat_score_rules():
    top = tt.heat_score(rank=1)
    low = tt.heat_score(rank=40)
    assert top > low
    assert tt.heat_score(rank=5, cross_platforms=3) > tt.heat_score(rank=5)
    assert tt.heat_score(rank=5, rank_delta=5) > tt.heat_score(rank=5)
    assert tt.heat_score(rank=5, focus=True) == tt.heat_score(rank=5) * 2
    assert tt.heat_score(rank=5, age_hours=80) < tt.heat_score(rank=5) * 0.3
    assert tt.heat_score(rank=5, hours_on_board=10) > tt.heat_score(rank=5)


async def test_collect_mock_and_cross_platform(api):
    db = api["db"]
    await tt.ensure_preset_sources(db)
    # 只启用头条热榜+微博，验证跨平台重合与失败留痕
    await db.col("toutiao_sources").update_many(
        {}, {"$set": {"enabled": False}})
    await db.col("toutiao_sources").update_many(
        {"seed_key": {"$in": ["toutiao_hot", "weibo_hot", "baidu_hot"]}},
        {"$set": {"enabled": True}})

    async def fetcher(url):
        if "baidu" in url:
            raise tt.MarketFetchError("robots 禁止采集，已跳过")
        return HTML, url

    res = await tt.collect(db, fetcher=fetcher)
    assert res["inserted"] == 4
    failed = [r for r in res["results"] if r["status"] == "failed"]
    assert failed and "robots" in failed[0]["error"]
    entry = await db.col("toutiao_entries").find_one(
        {"title": "某地出台新政策引关注"})
    assert entry["cross_platforms"] == 2
    ov = await tt.overview(db)
    assert ov["domains"] and ov["entries"]
    assert ov["entries"][0]["heat_score"] >= ov["entries"][-1]["heat_score"]


async def test_focus_weight_and_topics(api):
    db = api["db"]
    await tt.ensure_preset_sources(db)
    await db.col("toutiao_sources").update_many(
        {}, {"$set": {"enabled": False}})
    await db.col("toutiao_sources").update_one(
        {"seed_key": "toutiao_tech"}, {"$set": {"enabled": True}})
    await db.set_setting("toutiao_focus_domains", ["科技"])

    async def fetcher(url):
        return HTML, url

    await tt.collect(db, fetcher=fetcher)
    ov = await tt.overview(db)
    tech = next(d for d in ov["domains"] if d["domain"] == "科技")
    assert tech["focused"] is True
    res = await tt.generate_topics(db, top_n=2)
    assert res["created"] == 4  # 2 事件 × 两类（微头条观点/资讯解读）
    types = {c["toutiao_type"] for c in res["candidates"]}
    assert types == {"micro_opinion", "news_analysis"} == set(tt.TOPIC_TYPES)
    assert not (types & set(tt.LEGACY_TOPIC_TYPES))  # 热点不生成短素材/长篇题材
    assert all(c["evidence"]["heat_score"] for c in res["candidates"])
    # 重复生成不重复落池
    assert (await tt.generate_topics(db, top_n=2))["created"] == 0
    # 存量短故事素材/长篇题材热点候选不在 overview 展示为可操作选题
    from app.utils import new_id, now
    for ttype, label in tt.LEGACY_TOPIC_TYPES.items():
        await db.col("topic_candidates").insert_one({
            "_id": new_id("topic_"), "title": f"【{label}】存量热点",
            "source": "头条热点", "toutiao_type": ttype,
            "status": "candidate", "created_at": now(), "updated_at": now()})
    ov = await tt.overview(db)
    assert all(c.get("toutiao_type") not in tt.LEGACY_TOPIC_TYPES
               for c in ov["candidates"])


async def test_work_package_and_compliance(api):
    db = api["db"]

    async def fake_llm(db_, **kw):
        return {"parsed": {"titles": ["新政策来了", "三点看懂"],
                           "body": "开头三行。\n\n事件脉络与观点，来源待核实。",
                           "image_tips": ["用授权图"]}}

    work = await tt.create_work(
        db, title="新政策解读", domain="社会", work_type="article",
        event_title="某地出台新政策引关注", llm_caller=fake_llm)
    assert work["status"] == "ready"
    assert work["package"]["body"]
    assert work["package"]["titles"]
    assert "核对" in work["package"]["fact_check_note"]

    async def bad_llm(db_, **kw):
        return {"parsed": {"titles": ["爆料"], "body": "内部消息证实此事绝对是真的",
                           "image_tips": []}}

    blocked = await tt.create_work(
        db, title="爆料稿", work_type="micro", llm_caller=bad_llm)
    assert blocked["status"] == "blocked"
    assert blocked["package"]["body"] == ""
    assert blocked["compliance"]["hits"]


async def test_toutiao_api(api):
    client, base = api["client"], api["api"]
    ov = data(await client.get(base + "/toutiao/overview"))
    assert "综合" in ov["all_domains"] and ov["sources"]
    r = await client.put(base + "/toutiao/focus", json={"domains": ["科技", "不存在"]})
    assert data(r)["focus_domains"] == ["科技"]
